"""``ballast`` command-line interface.

Exit codes (stable, for scripts and agents):

====  ==========================================================================
0     success
1     a check failed (``doctor`` found failures, ``plan`` is infeasible,
      ``status`` reports the daemon not ready)
2     invalid input or configuration (including bind-safety refusal)
3     daemon unreachable
4     request refused by the daemon (404/409/410/422: unknown, conflict, ...)
5     authentication/authorization failed (401/403)
6     daemon unavailable or internal error (5xx), or the server failed to start
7     ``run``/``reserve``: the lease/reservation was lost while the command ran
127   ``run``/``reserve``: the command could not be executed
====  ==========================================================================

With ``--json``, results go to stdout as JSON and so does every failure, as
``{"error": {"code", "message"}}`` (``run``/``reserve`` with a COMMAND refuse
``--json``: stdout belongs to COMMAND). Diagnostics always go to stderr.

Client commands find the daemon and their bearer token as described in
:mod:`ballastd.clientconf`: flags, then ``BALLAST_*`` variables, then the
role's daemon token variable, then the user's default ``ballastd.toml`` /
``ballastd.env`` (what ``ballast service install`` uses), then loopback 7433.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial, wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, TypeVar, cast
from urllib.parse import urlencode, urlsplit

import click
from pydantic import ValidationError

from ballastd import __version__, hostos
from ballastd.advancedsettings import SETTINGS as ADVANCED_SETTINGS
from ballastd.advancedsettings import AdvancedBook, AdvancedSettings, AdvancedSettingsChange
from ballastd.autosettings import SETTINGS, AutoSettingsChange
from ballastd.client import (
    DEFAULT_URL,
    ApiError,
    BallastClient,
    DaemonUnreachable,
    names_no_timer,
    profile_acquire_timeout,
    quote_segment,
)
from ballastd.clientconf import (
    CONFIG_FILENAME,
    Role,
    local_url,
    resolve_connection,
    user_config_dir,
    without_other_daemon,
)
from ballastd.config import (
    DaemonConfig,
    DriverKind,
    links_directory,
    load_config,
    windows_problem,
)
from ballastd.delegation import resolve_config_cgroups
from ballastd.errors import (
    BallastError,
    BenchFailed,
    BenchResultMissing,
    ConfigError,
    PlatformUnsupportedError,
    StateStoreError,
)
from ballastd.identify import find_identity
from ballastd.links import link
from ballastd.ownership import Detected, OwnershipChange, OwnershipSettings
from ballastd.queuepolicy import DEFAULT_POLICY
from ballastd.transientscope import docker_path, new_unit, scope_prefix, wait_for_scope

if TYPE_CHECKING:
    from ballastd.api.schemas import DrainResponse
    from ballastd.bench.result import BenchResult
    from ballastd.bench.tune import PoolNow, TunePlan
    from ballastd.drivers.docker import DockerDriver
    from ballastd.store import StateStore
    from ballastd.topology import Topology

# Keep this module importable on every OS (incl. Windows, where there is no ``fcntl``):
# the daemon, its state store and the service manager are imported lazily, inside the
# commands that need them, and fail with ``platform_unsupported`` where unsupported.

__all__ = [
    "EXIT_AUTH",
    "EXIT_FAILED",
    "EXIT_INVALID",
    "EXIT_LEASE_LOST",
    "EXIT_NOT_EXECUTABLE",
    "EXIT_REFUSED",
    "EXIT_UNAVAILABLE",
    "EXIT_UNREACHABLE",
    "main",
]

EXIT_FAILED = 1
EXIT_INVALID = 2
EXIT_UNREACHABLE = 3
EXIT_REFUSED = 4
EXIT_AUTH = 5
EXIT_UNAVAILABLE = 6
EXIT_LEASE_LOST = 7
EXIT_NOT_EXECUTABLE = 127

_GIB = 2**30
_F = TypeVar("_F", bound=Callable[..., Any])
_T = TypeVar("_T")
_UNUSABLE = "The address or the token of ballastd cannot be used. `ballast tray` says why"
"""For a dialog of the tray, as the reason can quote either."""


# -- output helpers --------------------------------------------------------------------


def _fail(
    exit_code: int,
    code: str,
    message: str,
    *,
    as_json: bool = False,
    details: Any = None,
) -> NoReturn:
    """Exit with ``exit_code``: ``code: message`` on stderr, and the error envelope on
    stdout when ``as_json`` (with ``details`` when given)."""
    if as_json:
        error: dict[str, Any] = {"code": code, "message": message}
        if details is not None:
            error["details"] = details
        click.echo(json.dumps({"error": error}, sort_keys=True))
    click.echo(f"{code}: {message}", err=True)
    raise SystemExit(exit_code)


def _emit(as_json: bool, data: Any, human: Callable[[], str]) -> None:
    if as_json:
        click.echo(json.dumps(data, indent=2, sort_keys=True))
    else:
        click.echo(human())


def _gib(n: int | None) -> str:
    return "-" if n is None else f"{n / _GIB:.2f}GiB"


def _api_exit(exc: ApiError) -> int:
    if exc.status in (401, 403):
        return EXIT_AUTH
    if exc.status >= 500:
        return EXIT_UNAVAILABLE
    return EXIT_REFUSED


def _client_errors(as_json: bool, func: Callable[[], Any]) -> Any:
    try:
        return func()
    except DaemonUnreachable as exc:
        _fail(EXIT_UNREACHABLE, "daemon_unreachable", str(exc), as_json=as_json)
    except ApiError as exc:
        details = exc.details or None
        _fail(_api_exit(exc), exc.code, exc.message, as_json=as_json, details=details)
    except ValueError as exc:  # e.g. a NaN in the request body
        _fail(EXIT_INVALID, "invalid_argument", str(exc), as_json=as_json)


def json_option(func: _F) -> _F:
    return click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output.")(
        func
    )


def _connection_options(func: _F) -> _F:
    """``--url/--uds/--token/--timeout``, unresolved (see :func:`client_options`)."""
    for option in reversed(
        (
            click.option(
                "--url",
                default=None,
                help="Daemon base URL. Default: env BALLAST_URL, else [api] host/port of "
                "~/.config/ballastd/ballastd.toml, else " + DEFAULT_URL + ".",
            ),
            click.option(
                "--uds",
                default=None,
                help="Talk to the daemon over this Unix socket instead (env BALLAST_UDS).",
            ),
            click.option(
                "--token",
                default=None,
                help="Bearer token. Default: env BALLAST_TOKEN / BALLASTD_TOKEN, then the "
                "command's role variable (BALLASTD_READ_TOKEN or BALLASTD_MUTATE_TOKEN), then "
                "~/.config/ballastd/ballastd.env (mode 0600; only for the local daemon, never "
                "for an explicit --url/--uds/BALLAST_URL/BALLAST_UDS). Prefer env over the flag.",
            ),
            click.option(
                "--timeout", type=float, default=600.0, show_default=True, help="Seconds."
            ),
        )
    ):
        func = option(func)
    return func


def _warn(message: str) -> None:
    click.echo(f"ballast: warning: {message}", err=True)


def _resolve_client(
    role: Role,
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    *,
    as_json: bool = False,
    token_env: str | None = None,
    no_token: bool = False,
) -> BallastClient:
    conn = resolve_connection(
        role,
        url=url,
        uds=uds,
        token=token,
        token_env=token_env,
        warn=_warn,
    )
    chosen = None if no_token else conn.token
    return _make_client(conn.url, conn.uds, chosen, timeout, as_json=as_json)


def client_options(role: Role) -> Callable[[_F], _F]:
    """Inject ``client``: a daemon client resolved for a ``read`` or ``mutate`` command."""

    def decorate(func: _F) -> _F:
        @_connection_options
        @wraps(func)
        def wrapper(
            url: str | None, uds: str | None, token: str | None, timeout: float, **kwargs: Any
        ) -> Any:
            as_json = bool(kwargs.get("as_json", False))
            client = _resolve_client(role, url, uds, token, timeout, as_json=as_json)
            return func(client=client, **kwargs)

        return wrapper  # type: ignore[return-value]

    return decorate


def _make_client(
    url: str, uds: str | None, token: str | None, timeout: float, *, as_json: bool = False
) -> BallastClient:
    try:
        return BallastClient(url, uds=uds, token=token or None, timeout=timeout)
    except ValueError as exc:
        _fail(EXIT_INVALID, "invalid_argument", str(exc), as_json=as_json)


def _unsupported(exc: PlatformUnsupportedError, *, as_json: bool = False) -> NoReturn:
    _fail(EXIT_INVALID, exc.code, str(exc), as_json=as_json)


def _require_daemon_host(feature: str, *, as_json: bool = False) -> None:
    try:
        hostos.require_daemon_host(feature)
    except PlatformUnsupportedError as exc:
        _unsupported(exc, as_json=as_json)


def _containment(cfg: DaemonConfig) -> str:
    if hostos.is_macos():
        return ", process groups"
    if hostos.is_windows():
        return ", job objects"
    return f", cgroup_parent={cfg.daemon.cgroup_parent}"


def _require_servable(cfg: DaemonConfig, driver: DriverKind) -> None:
    """Exit unless this host can run ``driver`` with ``cfg``."""
    if hostos.is_windows():
        problem = windows_problem(cfg, driver)
        if problem is not None:
            _fail(EXIT_INVALID, PlatformUnsupportedError.code, f"on {sys.platform}, {problem}")
    elif driver in ("process", "demo"):
        require = hostos.require_linux if driver == "demo" else hostos.require_workload_host
        try:
            require(f"the {driver!r} driver (`ballast serve`)")
        except PlatformUnsupportedError as exc:
            _unsupported(exc)


def _load_config_or_exit(path: Path, *, as_json: bool = False) -> DaemonConfig:
    try:
        return load_config(path)
    except ConfigError as exc:
        _fail(EXIT_INVALID, exc.code, str(exc), as_json=as_json)
    except ValidationError as exc:
        _fail(EXIT_INVALID, "invalid_configuration", str(exc), as_json=as_json)


# -- root ------------------------------------------------------------------------------


@contextmanager
def _usage_errors(ctx: click.Context) -> Iterator[None]:
    try:
        yield
    except click.UsageError as exc:
        if not ctx.meta["json_errors"]:
            raise
        _fail(EXIT_INVALID, "invalid_argument", exc.format_message(), as_json=True)


class _BallastGroup(click.Group):
    """Click parses the root in parse_args and subcommands during invoke."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        options = args[: args.index("--")] if "--" in args else args
        ctx.meta["json_errors"] = "--json" in options
        with _usage_errors(ctx):
            return super().parse_args(ctx, args)

    def invoke(self, ctx: click.Context) -> Any:
        with _usage_errors(ctx):
            return super().invoke(ctx)


def _invoked_cli_name() -> str:
    """``ballast`` or ``ballastd``, whichever started this process."""
    name = Path(sys.argv[0]).stem.lower()
    return name if name in {"ballast", "ballastd"} else "ballast"


@click.group(cls=_BallastGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name=_invoked_cli_name())
def main() -> None:
    """Coordinate memory-heavy local AI workloads."""


main.add_command(link)


# -- serve -----------------------------------------------------------------------------


def configure_daemon_logging(log_level: str, *, audit: bool = True) -> None:
    """stderr logging for ``serve``: ``log_level`` for diagnostics, audit lines at INFO.

    The audit logger gets its own level, so its INFO records pass whatever
    ``--log-level`` says; they reach stderr through the root handler (journald
    under systemd). uvicorn configures only its own loggers and is unaffected.
    """
    from ballastd.audit import AUDIT_LOGGER  # noqa: PLC0415

    logging.basicConfig(
        level=log_level.upper(),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    audit_logger = logging.getLogger(AUDIT_LOGGER)
    audit_logger.setLevel(logging.INFO if audit else logging.CRITICAL + 1)


def _token_environ(env_file: Path | None, read_var: str, mutate_var: str) -> Mapping[str, str]:
    """``os.environ`` plus the token variables of ``--env-file`` (never exported)."""
    if env_file is None:
        return os.environ
    from ballastd.envfile import merge_environment, read_env_file  # noqa: PLC0415

    return merge_environment(os.environ, read_env_file(env_file, {read_var, mutate_var}))


@main.command()
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    envvar="BALLASTD_CONFIG",
    required=True,
    help="ballastd.toml (env BALLASTD_CONFIG).",
)
@click.option("--host", default=None, help="TCP bind address (default from config: 127.0.0.1).")
@click.option("--port", type=click.IntRange(0, 65535), default=None, help="TCP port.")
@click.option(
    "--uds", type=click.Path(path_type=Path), default=None, help="Also serve on this Unix socket."
)
@click.option("--no-tcp", is_flag=True, help="Serve only on the Unix socket.")
@click.option(
    "--demo", is_flag=True, help="Demo driver: real argv children, no cgroups, synthetic memory."
)
@click.option("--fake", is_flag=True, help="Fake driver: never spawns anything.")
@click.option(
    "--read-token-env",
    default="BALLASTD_READ_TOKEN",
    show_default=True,
    help="Env var holding read-scope bearer token(s), comma-separated.",
)
@click.option(
    "--mutate-token-env",
    default="BALLASTD_MUTATE_TOKEN",
    show_default=True,
    help="Env var holding mutate-scope bearer token(s), comma-separated.",
)
@click.option(
    "--env-file",
    type=click.Path(path_type=Path),  # no Click stat(): envfile checks the open fd
    default=None,
    help="Read the token variables from this KEY=VALUE file (must be a regular "
    "file only this user can open: mode 0600, not a symlink). Only the --read-token-env / "
    "--mutate-token-env names are allowed; a variable set both here and in the "
    "environment is an error (no precedence). Values are never exported to workloads.",
)
@click.option(
    "--log-level",
    type=click.Choice(["debug", "info", "warning", "error"]),
    default="warning",
    show_default=True,
    help="Diagnostics level. Decision audit lines (ballastd.audit) are INFO and logged "
    "regardless, unless --no-audit-log.",
)
@click.option(
    "--audit-log/--no-audit-log",
    default=True,
    show_default=True,
    help="One structured 'event=... key=value' line on stderr (journald) per admission, "
    "eviction, lease/reservation/workload transition and drain. Never contains tokens.",
)
def serve(
    config_path: Path,
    host: str | None,
    port: int | None,
    uds: Path | None,
    no_tcp: bool,
    demo: bool,
    fake: bool,
    read_token_env: str,
    mutate_token_env: str,
    env_file: Path | None,
    log_level: str,
    audit_log: bool,
) -> None:
    """Run the ballastd daemon (HTTP API + /mcp)."""
    _require_daemon_host("running the ballastd daemon (`ballast serve`)")
    from ballastd.api.auth import AuthConfig, ensure_bind_allowed  # noqa: PLC0415 - light CLI
    from ballastd.api.runtime import ServerSettings  # noqa: PLC0415
    from ballastd.api.server import create_app  # noqa: PLC0415
    from ballastd.api.server import serve as run_server  # noqa: PLC0415

    if demo and fake:
        _fail(EXIT_INVALID, "invalid_argument", "--demo and --fake are mutually exclusive")
    cfg = _load_config_or_exit(config_path)
    driver: DriverKind = "demo" if demo else "fake" if fake else cfg.daemon.driver
    _require_servable(cfg, driver)
    socket_path = uds or (Path(cfg.api.uds) if cfg.api.uds else None)
    if no_tcp and socket_path is None:
        _fail(EXIT_INVALID, "invalid_argument", "--no-tcp requires --uds")
    # Validate every input before touching cgroups (resolving "auto" may move this process).
    try:
        environ = _token_environ(env_file, read_token_env, mutate_token_env)
        auth = AuthConfig.from_env(environ, read_var=read_token_env, mutate_var=mutate_token_env)
        if not no_tcp:
            ensure_bind_allowed(host or cfg.api.host, auth)
        cfg = resolve_config_cgroups(cfg, driver)
    except (ConfigError, PlatformUnsupportedError) as exc:
        _fail(EXIT_INVALID, exc.code, str(exc))
    configure_daemon_logging(log_level, audit=audit_log)
    try:
        settings = ServerSettings(
            config=cfg,
            driver=driver,
            auth=auth,
            host=host or cfg.api.host,
            port=cfg.api.port if port is None else port,
            uds=socket_path,
            tcp=not no_tcp,
            links_dir=links_directory(cfg, config_path),
        )
        app = create_app(settings)
    except (ConfigError, PlatformUnsupportedError) as exc:
        _fail(EXIT_INVALID, exc.code, str(exc))

    def started(sockets: list[socket.socket]) -> None:
        where = []
        if settings.tcp:
            where.append(f"http://{settings.host}:{sockets[0].getsockname()[1]}")
        if settings.uds is not None:
            where.append(f"unix:{settings.uds}")
        auth_state = "bearer auth" if auth.enabled else "no auth (loopback only)"
        scopes = _containment(cfg) if driver == "process" else ""
        click.echo(
            f"ballastd {__version__} listening on {', '.join(where)} "
            f"(driver={driver}{scopes}, {auth_state})",
            err=True,
        )

    try:
        ok = run_server(app, settings, log_level=log_level, on_started=started)
    except (ConfigError, PlatformUnsupportedError) as exc:
        _fail(EXIT_INVALID, exc.code, str(exc))
    except OSError as exc:
        _fail(EXIT_UNAVAILABLE, "bind_failed", str(exc))
    if not ok:
        _fail(EXIT_UNAVAILABLE, "startup_failed", "see log above (state store or recovery)")


# -- demo ------------------------------------------------------------------------------


@main.command()
@click.option(
    "--port", type=click.IntRange(1, 65535), default=None, help="TCP port (default: 17433)."
)
def demo(port: int | None) -> None:
    """Run made-up machines to show the tray and the web GUI, until Ctrl+C.

    Starts no programs, and is separate from the real daemon: loopback only, a port and a
    temporary state directory of its own, no configuration, no tokens. See docs/DEMO.md.
    """
    from ballastd.api.server import serve as run_server  # noqa: PLC0415
    from ballastd.demo import DEMO_HOST, DEMO_PORT, demo_app, load_initial  # noqa: PLC0415

    port = DEMO_PORT if port is None else port
    url = f"http://{DEMO_HOST}:{port}"

    def started(_: list[socket.socket]) -> None:
        threading.Thread(target=load_initial, args=(url,), daemon=True).start()
        click.echo(f"Demo running. Nothing in it is real. Ctrl+C ends it.\n  Web GUI: {url}/ui")
        click.echo(f"  Tray:    ballast tray --url {url}")

    def finish(*_: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGINT, finish)
    signal.signal(signal.SIGTERM, finish)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, lambda *_: signal.raise_signal(signal.SIGTERM))
    configure_daemon_logging("error", audit=False)
    with tempfile.TemporaryDirectory(prefix="ballastd-demo-", ignore_cleanup_errors=True) as work:
        app, settings = demo_app(Path(work), port)
        try:
            ok = run_server(app, settings, log_level="error", on_started=started)
        except OSError as exc:
            _fail(EXIT_UNAVAILABLE, "bind_failed", str(exc))
        if not ok:
            _fail(EXIT_UNAVAILABLE, "startup_failed", "the demo did not start")


# -- status / plan ---------------------------------------------------------------------


_RESERVED_NOTE = (
    "note: headroom is a conservative admission bound; unattributed reservations are "
    "held in full on top of what their jobs already took from available"
)


def _pool_line(p: dict[str, Any]) -> str:
    reserved = p.get("reserved_bytes", 0)
    line = (
        f"  {p['pool']:<14} {p['kind']:<8} available={_gib(p['observed_available_bytes'])} "
        f"floor={_gib(p['floor_bytes'])} debt={_gib(p['debt_bytes'])} "
        f"reserved={_gib(reserved)} headroom={_gib(p['headroom_bytes'])} "
        f"admissible={_gib(p.get('admissible_bytes'))}"
    )
    if reserved:
        owed = p.get("reservation_debt_bytes")
        line += f" reservation_debt={_gib(reserved if owed is None else owed)}"
    if _unattributed(p):
        line += f" observed_headroom={_gib(p.get('observed_headroom_bytes'))}"
    if "level" in p:
        line += f" level={p['level']}"
    if p.get("settling_bytes"):
        line += f" settling={_gib(p['settling_bytes'])}"
    if swap := p.get("swap"):
        line += f"\n    swap: {_gib(swap['used_bytes'])} of {_gib(swap['total_bytes'])} in use"
        if (moved_in := swap.get("in_bytes_per_s")) is not None:
            moved_out = swap.get("out_bytes_per_s") or 0
            line += f", in {moved_in / 2**20:.1f} MiB/s, out {moved_out / 2**20:.1f} MiB/s"
    return line


def _unattributed(p: dict[str, Any]) -> bool:
    """Whether a reservation is held in full. A daemon that does not say attributes nothing."""
    amount = p.get("unattributed_reserved_bytes")
    return bool(p.get("reserved_bytes", 0) if amount is None else amount)


def _human_status(data: dict[str, Any]) -> str:
    lines = [f"ballastd {data['version']} driver={data['driver']} generation={data['generation']}"]
    lines.append("pools:")
    lines += [_pool_line(p) for p in data["pools"]]
    if commit := data.get("commit"):
        lines.append(
            f"commit (RAM + page file): limit={_gib(commit['limit_bytes'])} "
            f"available={_gib(commit['available_bytes'])} debt={_gib(commit['debt_bytes'])} "
            f"reserved={_gib(commit['reservation_debt_bytes'])} "
            f"headroom={_gib(commit['headroom_bytes'])} floor={_gib(commit['floor_bytes'])} "
            f"admissible={_gib(commit['admissible_bytes'])}"
            + ("" if commit["enforced"] else " (not enforced)")
        )
    if any(_unattributed(p) for p in data["pools"]):
        lines.append(f"  {_RESERVED_NOTE}")
    if problem := data.get("measurement_problem"):
        lines.append(f"  GPU memory not fully measured: {problem}")
    lines.append(f"workloads: {len(data['workloads'])}")
    for w in data["workloads"]:
        charges = ", ".join(f"{d}={_gib(b)}" for d, b in sorted(w["charges"].items()))
        lines.append(f"  {w['workload_id']:<30} {w['state']:<9} owner={w['owner']} {charges}")
        if w.get("readiness"):
            lines.append(f"    readiness: {w['readiness']}")
        lines += [f"    {line}" for line in _progress_and_memory(w)]
    lines.append(f"leases: {len(data['leases'])}")
    for lease in data["leases"]:
        exp = lease.get("expires_in_s")
        until = "never" if exp is None else f"{exp:.0f}s"
        lines.append(
            f"  {lease['lease_id']:<24} {lease['workload_id']:<30} owner={lease['owner']} "
            f"expires_in={until}"
        )
    lines += [f"  {_evicted_line(e)}" for e in data.get("endings", ()) if e["reason"] == "evicted"]
    reservations = data.get("reservations") or []
    lines.append(f"reservations: {len(reservations)}{_coverage_text(data)}")
    lines += [f"  {_reservation_line(r)}" for r in reservations]
    lines += _queue_lines(data.get("queue"))
    lines += _pressure_lines(data)
    if (sweep := _sweep_line(data)) is not None:
        lines.append(sweep)
    if data.get("inconsistent"):
        lines.append(f"INCONSISTENT: {data['inconsistent']}")
    return "\n".join(lines)


def _pressure_lines(data: dict[str, Any]) -> list[str]:
    """What stops new work on this host, and what does not work now."""
    lines, psi = [], data["psi"]
    if guard := data.get("pressure_guard"):
        lines += _guard_lines(guard)
    elif psi["enabled"]:
        lines.append(
            f"psi: some.avg10={psi['some_avg10']} full.avg10={psi['full_avg10']} "
            f"thrashing={psi['thrashing']}"
            + ("" if psi.get("some_limit") is None else f" starts_stop_at={psi['some_limit']}")
        )
    else:
        lines.append(_no_guard_line(data))
    if listener := data.get("link_listener"):
        lines.append(_listener_line(listener))
    if problem := data.get("telemetry_problem"):
        lines.append(f"crash log: cannot be written ({problem})")
    if (pressure := psi.get("level")) is not None:
        free = psi.get("available_percent")
        lines.append(
            f"memory pressure: {pressure}" + ("" if free is None else f" ({free}% available)")
        )
    return lines


def _guard_figure(value: float | None, unit: str) -> str:
    if value is None:
        return "-"
    match unit:
        case "bytes":
            return _gib(int(value))
        case "bytes_per_s":
            return f"{value / 2**20:.1f} MiB/s"
        case "percent":
            return f"{value:.1f}%"
        case _:
            return f"{value:g}"


def _guard_lines(guard: dict[str, Any]) -> list[str]:
    """What the macOS guard looks at now, with the limits in force."""
    if not guard["enforced"]:
        first = "pressure guard: macOS, off (`ballast advanced set macos_guard=on`)"
    elif guard["refusing"]:
        first = f"pressure guard: macOS, REFUSING new work: {guard['reason']}"
    else:
        first = "pressure guard: macOS, on"
    lines = [first]
    for each in guard["signals"]:
        now = (
            (each["detail"] or "-")
            if each["unit"] == "level"
            else _guard_figure(each["value"], each["unit"])
        )
        limit = each["limit"]
        side = "refuses below" if each["name"] == "disk" else "refuses from"
        held = "" if limit is None else f", {side} {_guard_figure(limit, each['unit'])}"
        lines.append(f"  {each['label'].rstrip(',')}: {now}{held} [{each['state']}]")
    for each in guard["heavy_programs"]:
        size = _gib(each["rss_bytes"])
        lines.append(f"    {each['name']}: up to {size} in {each['processes']} process(es)")
    return lines


def _no_guard_line(data: dict[str, Any]) -> str:
    if commit := data.get("commit"):
        how = "on" if commit["enforced"] else "off (`ballast advanced set commit_guard=on`)"
        return f"pressure guard: commit limit of Windows, {how}"
    return "pressure guard: PSI (Linux), off or not available for this driver"


def _listener_line(listener: dict[str, Any]) -> str:
    why = (listener.get("reason") or "failed").replace("_", " ")
    code = listener.get("errno_name") or listener.get("errno")
    again = f", tried {listener['tries']} times, trying again"
    return (
        f"links: no other machine can connect here: {why}"
        + ("" if code is None else f" ({code})")
        + (again if listener["state"] == "retrying" else "")
    )


def _queue_lines(queue: dict[str, Any] | None) -> list[str]:
    if queue is None:
        return []
    lines = [f"queue: {len(queue['waiting'])} waiting, policy {queue['policy']}"]
    for each in queue["waiting"]:
        place = f" on {each['environment_name']}" if "environment_name" in each else ""
        given = f" estimate={each['estimate_s']:g}s" if each.get("estimate_s") else ""
        lines.append(
            f"  {each['id']:<30} {_gib(each['bytes'])}{place} owner={each['owner']} "
            f"priority={each['priority']}{given} waited={each['waited_s']:.0f}s for={each['stage']}"
        )
    return lines


def _evicted_line(ending: dict[str, Any]) -> str:
    after = ending.get("retry_after_s")
    wait = "" if after is None else f"; retry after {math.ceil(after)}s, or once it fits"
    cause = ending.get("evicted_for") or {}
    whom = f"{cause['kind']} {cause['id']}" if cause.get("id") else "other work"
    return (
        f"evicted: {ending['workload_id']} was stopped to free memory for {whom}, "
        f"{ending['age_s']:.0f}s ago{wait}"
    )


def _progress_and_memory(w: dict[str, Any]) -> list[str]:
    """How far a start is and where the memory is, as far as the daemon tells."""
    lines = []
    if (age := w.get("starting_for_s")) is not None:
        typical = w.get("typical_start_s")
        usual = "" if typical is None else f", usually {_minutes(typical)}"
        lines.append(f"starting for {_minutes(age)}{usual}")
    memory = w.get("memory") or {}
    names = (("gpu_bytes", "gpu"), ("host_bytes", "host"), ("kv_cache_bytes", "kv_cache_reserved"))
    parts = [f"{name}={_gib(memory[key])}" for key, name in names if memory.get(key) is not None]
    if parts:
        lines.append(f"memory: {' '.join(parts)}")
    return lines


def _sweep_line(data: dict[str, Any]) -> str | None:
    """A warning when the pool figures are old or the last sweep failed, else ``None``."""
    age = data.get("last_sweep_age_s")
    seen = "never" if age is None else f"{age:.1f}s ago ({data.get('last_sweep_at')})"
    if error := data.get("last_sweep_error"):
        return f"SWEEP FAILING: {error}; figures above were observed {seen}"
    if data.get("sweep_stale"):
        return f"SWEEP STALE: figures above were observed {seen}"
    return None


def _coverage_text(data: dict[str, Any]) -> str:
    """Two separate figures: who the reservations are for, and whose memory is measured."""
    found = data.get("reservation_coverage")
    if not found or not found["active"]:
        return ""
    return (
        f" ({found['identified']} say who they are for, {found['measured']} have their "
        "memory measured)"
    )


def _identity_text(r: dict[str, Any]) -> str:
    who = r.get("identity") or {}
    names = (("thread_id", "thread"), ("run_id", "run"), ("job_id", "job"), ("command", "program"))
    parts = [f"{name}={who[key]}" for key, name in names if who.get(key)]
    return f" for[{' '.join(parts)}]" if parts else " for[not said]"


def _reservation_line(r: dict[str, Any]) -> str:
    label = f" label={r['label']!r}" if r.get("label") else ""
    return (
        f"{r['reservation_id']:<18} {r['pool']:<10} {_gib(r['bytes'])} owner={r['owner']} "
        f"expires_in={r['expires_in_s']:.0f}s{label}{_identity_text(r)} "
        f"{_attribution_text(r)}"
    )


def _attribution_text(r: dict[str, Any]) -> str:
    kind = r.get("attribution", "unattributed")
    if kind == "unattributed":
        why = r.get("attribution_problem")
        return f"UNATTRIBUTED (held in full{f': {why}' if why else ''})"
    where = r.get("cgroup") if kind == "cgroup" else r.get("pid")
    used = r.get("usage_bytes")
    state = (
        "not measured (held in full)"
        if used is None
        else f"used={_gib(used)} still_held={_gib(r.get('debt_bytes'))}"
    )
    return f"{kind}={where} {state}"


def _open_state(path: Path, *, read_only: bool = True) -> StateStore:
    """Open a local store; imported on use to keep the client commands light."""
    store: StateStore = importlib.import_module("ballastd.store").StateStore.open(
        path, read_only=read_only
    )
    return store


def _local_status(path: Path, as_json: bool) -> None:
    _require_daemon_host("reading a local state store", as_json=as_json)
    try:
        with _open_state(path) as store:
            workloads = [
                w.model_dump(mode="json")
                for w in store.list_workloads()
                if w.state.value not in ("stopped", "failed")
            ]
            leases = [lease.model_dump(mode="json") for lease in store.list_leases()]
    except StateStoreError as exc:
        _fail(EXIT_INVALID, exc.code, str(exc), as_json=as_json)
    data = {"source": str(path), "workloads": workloads, "leases": leases}

    def human() -> str:
        lines = [f"local state {path} (read-only; daemon not queried)"]
        lines += [f"  {w['workload_id']:<30} {w['state']:<9} owner={w['owner']}" for w in workloads]
        lines.append(f"leases: {len(leases)}")
        return "\n".join(lines)

    _emit(as_json, data, human)


@main.command()
@_connection_options
@click.option(
    "--state",
    "state_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Read this state store read-only instead of querying the daemon.",
)
@json_option
def status(
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    state_path: Path | None,
    as_json: bool,
) -> None:
    """Show memory pools, headroom, workloads, leases, reservations and the pressure guard.

    Exits 1 if the daemon reports itself inconsistent or not ready.
    """
    if state_path is not None:  # offline: no daemon, so no endpoint/token discovery
        _local_status(state_path, as_json)
        return
    client = _resolve_client("read", url, uds, token, timeout, as_json=as_json)
    data = _client_errors(as_json, lambda: client.call("GET", "/status"))
    ready = _client_errors(as_json, lambda: client.request("GET", "/ready"))
    if ready.status not in (200, 503):
        _client_errors(as_json, lambda: client.call("GET", "/ready"))  # report the error
    checks = (ready.data or {}).get("checks") or {}
    failing = sorted(n for n, c in checks.items() if isinstance(c, dict) and not c.get("ok"))
    _emit(as_json, {**data, "ready": ready.status == 200}, lambda: _human_status(data))
    if data.get("inconsistent") or ready.status != 200:
        click.echo(f"ballast status: daemon not ready ({', '.join(failing)})", err=True)
        raise SystemExit(EXIT_FAILED)


@main.command()
@click.argument("workload")
@client_options("read")
@json_option
def plan(client: BallastClient, workload: str, as_json: bool) -> None:
    """Dry run: would WORKLOAD fit now, and what would be evicted? Changes nothing."""
    data = _client_errors(as_json, lambda: client.call("POST", "/plan", {"workload": workload}))

    def human() -> str:
        lines = [f"{workload}: {data['summary']}"]
        for p in data["pools"]:
            lines.append(
                f"  {p['pool']:<14} required={_gib(p['required_bytes'])} "
                f"headroom={_gib(p['headroom_bytes'])} recovered={_gib(p['recovered_bytes'])} "
                f"{'ok' if p['satisfied'] else 'SHORT'}"
            )
        if data.get("dependants"):
            lines.append(f"  used by: {', '.join(data['dependants'])} (depends_on a victim)")
        if data.get("startup_warning"):
            lines.append(f"  warning: {data['startup_warning']}")
        if data.get("thrashing"):
            lines.append(f"  the memory guard would refuse: {data.get('thrash_reason')}")
        return "\n".join(lines)

    _emit(as_json, data, human)
    if not data["feasible"] or data.get("thrashing"):
        raise SystemExit(EXIT_FAILED)


def _headroom_option(name: str, text: str) -> Callable[[_F], _F]:
    """A flag for one request, with the range of its advanced setting."""
    each = ADVANCED_SETTINGS[f"headroom_{name}"]
    return click.option(
        f"--{name.replace('_', '-')}",
        name,
        type=click.IntRange(int(each.low), int(each.high)),
        default=None,
        metavar="N",
        help=f"{text} Default: the advanced setting {each.name}.",
    )


def _human_headroom(found: dict[str, Any]) -> str:
    usable = found["available_headroom_mib"]
    age = found["observed_age_s"]
    lines = [
        f"{found['scale_action']}: {found['recommended_additional_workers']} more worker(s), "
        f"{found['safe_total_concurrency']} in total",
        f"  {found['reason']}",
        f"  limited by: {found['limiting_factor']}",
        f"  usable memory: {'not known' if usable is None else f'{usable} MiB'} "
        f"(pool {found['pool'] or '-'}, "
        + ("not measured yet)" if age is None else f"measured {age:.1f}s ago)"),
        f"  counted with: {found['per_worker_mib']} MiB for each worker, {found['reserve_mib']} "
        f"MiB kept back, at most {found['max_recommended_slots']} at once, "
        f"{found['active_workers']} active",
    ]
    return "\n".join(lines)


@main.command()
@_headroom_option("per_worker_mib", "Memory that one worker needs, in MiB.")
@_headroom_option("reserve_mib", "Memory to leave free on top of the safety floor, in MiB.")
@_headroom_option("max_recommended_slots", "Never recommend more workers in total than this.")
@client_options("read")
@json_option
def headroom(client: BallastClient, as_json: bool, **given: int | None) -> None:
    """How many more parallel workers are safe to start now, and what limits that.

    It reserves nothing: hold memory for each worker with `ballast reserve`, then ask again.
    """
    query = urlencode({name: value for name, value in given.items() if value is not None})
    path = f"/headroom?{query}" if query else "/headroom"
    found = _client_errors(as_json, lambda: client.call("GET", path))
    _emit(as_json, found, lambda: _human_headroom(found))


def _human_optimise_plan(plan: dict[str, Any]) -> str:
    lines = []
    for found in plan["reclaim"]:
        frees = ", ".join(f"{_gib(b)} of {pool}" for pool, b in found["frees"].items())
        lines.append(
            f"evict {found['workload_id']} (held by {found['owner']}, idle for "
            f"{_minutes(found['idle_s'])}): frees {frees or 'nothing'}"
        )
        if found["dependants"]:
            lines.append(f"  used by: {', '.join(found['dependants'])}")
    lines += [f"keep  {k['workload_id']}: {k['reason']}" for k in plan["kept"]]
    if not plan["reclaim"]:
        lines.append("nothing to optimise")
    if "level" in plan:
        lines.append(f"memory: {plan['level']}")
    lines += [f"note  {a['reason']}" for a in plan.get("advice", ())]
    return "\n".join(lines)


def _minutes(seconds: float) -> str:
    return f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min"


def _human_optimised(done: dict[str, Any]) -> str:
    lines = [f"evicted {wid}: its memory is free" for wid in done["stopped"]]
    lines += [f"skipped {s['workload_id']}: {s['reason']}" for s in done["skipped"]]
    lines += [f"NOT RELEASED {f['workload_id']}: {f['reason']}" for f in done["failed"]]
    return "\n".join(lines)


def _optimise_plan(client: BallastClient, as_json: bool) -> Any:
    try:
        return client.call("POST", "/optimise/plan")
    except ApiError as exc:
        if exc.code != "not_found":
            raise
        _fail(EXIT_REFUSED, "not_supported", "this daemon is older than 0.4.0", as_json=as_json)


@main.command()
@_connection_options
@click.option("--dry-run", is_flag=True, help="Only show the plan (a read token is enough).")
@click.option("--yes", is_flag=True, help="Apply the plan without asking.")
@json_option
def optimise(
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    dry_run: bool,
    yes: bool,
    as_json: bool,
) -> None:
    """Free the memory of idle workloads: shows a plan, asks, then evicts.

    Every workload whose server reports no use for a while is in the plan, unless it was
    used several times lately or its policy pins it (reclaim_idle = false or
    evictable = false). The plan says why. Each one is checked again right before
    it is stopped, and skipped if it was used. With --json nothing is applied without
    --yes. Exits 1 if memory could not be released.
    """
    if dry_run and yes:
        _fail(
            EXIT_INVALID,
            "invalid_arguments",
            "--dry-run and --yes exclude each other",
            as_json=as_json,
        )
    client = _resolve_client(
        "read" if dry_run else "mutate", url, uds, token, timeout, as_json=as_json
    )
    plan = _client_errors(as_json, lambda: _optimise_plan(client, as_json))
    if not as_json:
        click.echo(_human_optimise_plan(plan))
    if dry_run or plan["plan_id"] is None or (as_json and not yes):
        if as_json:
            _emit(as_json, {"plan": plan, "result": None}, str)
        return
    if not yes:
        if sys.stdin is None:
            _fail(EXIT_INVALID, "no_terminal", "cannot ask here: use --yes or --dry-run")
        click.confirm("Evict these now?", abort=True)
    done = _client_errors(
        as_json, lambda: client.call("POST", "/optimise/apply", {"plan_id": plan["plan_id"]})
    )
    _emit(as_json, {"plan": plan, "result": done}, lambda: _human_optimised(done))
    if done["failed"]:
        raise SystemExit(EXIT_FAILED)


@main.group()
def advanced() -> None:
    """Advanced settings: the order of waiting work, the guard for the commit limit of Windows, how
    often the daemon looks at the memory, and how `ballast bench` (bench_*) and `ballast tune`
    (tune_*) work. macos_* and heavy_* are the limits of the guard on macOS, telemetry_* is the
    crash log. A limit of 0 turns its check off.

    Changes apply at once and stay after a restart. They count more than [advanced]
    in ballastd.toml.
    """


def _human_advanced(found: dict[str, Any]) -> str:
    came = {"saved": "changed here", "config": "from ballastd.toml", "default": "default"}
    lines = [f"warning: {found['problem']}"] if found["problem"] else []
    for each in found["settings"]:
        value = _setting_text(each, each["value"])
        if each["unit"] == "switch":
            allowed = "on or off"
        elif each["unit"] == "choice":
            allowed = "one of " + ", ".join(each["choices"])
        elif each["unit"] == "folder":
            allowed = "a folder"
        else:
            low, high = (_setting_text(each, each[end]) for end in ("minimum", "maximum"))
            allowed = f"{low} to {high}"
        lines.append(f"  {each['name']:<30} {value:>10}  {allowed}, {came[each['source']]}")
    return "\n".join(lines)


def _setting_text(each: dict[str, Any], value: Any) -> str:
    match each["unit"]:
        case "switch":
            return "on" if value else "off"
        case "folder":
            return value or "(user data)"
        case "choice":
            return str(value)
        case "bytes":
            return _gib(value) if value >= 2**30 or not value else f"{value / 2**20:g}MiB"
        case unit:
            return f"{value:g}{ {'percent': '%', 'seconds': ' s'}.get(unit, '') }"


def _setting_problems(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, e['loc']))} "
        + (
            "is no setting; `ballast advanced show` lists them"
            if e["type"] == "extra_forbidden"
            else e["msg"].removeprefix("Value error, ")
        )
        for e in exc.errors()
    )


def _change_advanced(client: BallastClient, values: dict[str, Any], as_json: bool) -> None:
    try:
        change = AdvancedSettingsChange.model_validate(values)
    except ValidationError as exc:
        _fail(EXIT_INVALID, "invalid_setting", _setting_problems(exc), as_json=as_json)
    body = change.model_dump(exclude_unset=True)
    found = _client_errors(
        as_json, lambda: _auto_call(client, "POST", "/settings/advanced", body, as_json)
    )
    _emit(as_json, found, lambda: _human_advanced(found))


def _setting_value(name: str, text: str) -> object:
    """What ``text`` means for ``name``; text that means nothing is refused by the model."""
    each = ADVANCED_SETTINGS.get(name)
    if each is not None and each.unit == "switch":
        return {"on": True, "true": True, "off": False, "false": False}.get(text.lower(), text)
    if each is not None and each.unit in ("folder", "choice"):
        return text
    if each is not None and each.unit in ("seconds", "percent", "count"):
        try:
            return int(text) if each.unit == "count" else float(text)
        except ValueError:
            return text
    from ballastd.strict import parse_byte_quantity  # noqa: PLC0415

    try:
        return int(text) if text.isdigit() else parse_byte_quantity(text)
    except ValueError:
        return text


def _setting_values(changes: tuple[str, ...]) -> dict[str, object]:
    pairs = [change.partition("=") for change in changes]
    return {name: _setting_value(name, text) for name, _, text in pairs}


@advanced.command("show")
@_connection_options
@json_option
def advanced_show(
    url: str | None, uds: str | None, token: str | None, timeout: float, as_json: bool
) -> None:
    """Show each setting: value, allowed values, and where it comes from."""
    client = _resolve_client("read", url, uds, token, timeout, as_json=as_json)
    found = _client_errors(
        as_json, lambda: _auto_call(client, "GET", "/settings/advanced", None, as_json)
    )
    _emit(as_json, found, lambda: _human_advanced(found))


@advanced.command("set")
@click.argument("changes", nargs=-1, required=True, metavar="NAME=VALUE...")
@_connection_options
@json_option
def advanced_set(
    changes: tuple[str, ...],
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    as_json: bool,
) -> None:
    """Change settings, for example: ballast advanced set commit_floor_bytes=2GiB"""
    client = _resolve_client("mutate", url, uds, token, timeout, as_json=as_json)
    _change_advanced(client, _setting_values(changes), as_json)


@advanced.command("reset")
@click.argument("names", nargs=-1, metavar="[NAME...]")
@click.option("--all", "everything", is_flag=True, help="Every setting.")
@_connection_options
@json_option
def advanced_reset(
    names: tuple[str, ...],
    everything: bool,
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    as_json: bool,
) -> None:
    """Forget changes: back to ballastd.toml or the defaults."""
    if bool(names) == everything:
        _fail(EXIT_INVALID, "invalid_arguments", "name settings, or use --all", as_json=as_json)
    client = _resolve_client("mutate", url, uds, token, timeout, as_json=as_json)
    _change_advanced(client, dict.fromkeys(ADVANCED_SETTINGS if everything else names), as_json)


@main.group()
def auto() -> None:
    """Auto Optimise: turn it on or off, and change when it acts.

    Changes apply at once and stay after a restart. They count more than [auto_optimise]
    in ballastd.toml. Whether it is on does not stay: it is off after each start.
    """


def _human_auto(found: dict[str, Any]) -> str:
    came = {"saved": "changed here", "config": "from ballastd.toml", "default": "default"}
    unit = {"percent": "%", "seconds": " s", "count": ""}
    lines = [f"Auto Optimise: {found['mode']}"]
    if found["problem"]:
        lines.append(f"warning: {found['problem']}")
    for each in found["settings"]:
        value = f"{each['value']:g}{unit[each['unit']]}"
        lines.append(
            f"  {each['name']:<24} {value:>8}  {each['minimum']:g} to {each['maximum']:g}, "
            f"{came[each['source']]}"
        )
    return "\n".join(lines)


def _auto_call(client: BallastClient, method: str, path: str, body: Any, as_json: bool) -> Any:
    try:
        return client.call(method, path, body)
    except ApiError as exc:
        if exc.status not in (404, 405):
            raise
        _fail(EXIT_REFUSED, "not_supported", "this daemon is too old for this", as_json=as_json)


def _change_auto(client: BallastClient, values: dict[str, Any], as_json: bool) -> None:
    try:
        change = AutoSettingsChange.model_validate(values)
    except ValidationError as exc:
        problems = [
            f"{'.'.join(map(str, e['loc']))} "
            + (
                "is no setting; `ballast auto show` lists them"
                if e["type"] == "extra_forbidden"
                else e["msg"].removeprefix("Value error, ")
            )
            for e in exc.errors()
        ]
        _fail(EXIT_INVALID, "invalid_setting", "; ".join(problems), as_json=as_json)
    body = change.model_dump(exclude_unset=True)
    found = _client_errors(
        as_json, lambda: _auto_call(client, "POST", "/optimise/settings", body, as_json)
    )
    _emit(as_json, found, lambda: _human_auto(found))


@auto.command("show")
@_connection_options
@json_option
def auto_show(
    url: str | None, uds: str | None, token: str | None, timeout: float, as_json: bool
) -> None:
    """Show the mode and each setting: value, allowed range, and where it comes from."""
    client = _resolve_client("read", url, uds, token, timeout, as_json=as_json)
    found = _client_errors(
        as_json, lambda: _auto_call(client, "GET", "/optimise/settings", None, as_json)
    )
    _emit(as_json, found, lambda: _human_auto(found))


@auto.command("set")
@click.argument("changes", nargs=-1, required=True, metavar="NAME=VALUE...")
@_connection_options
@json_option
def auto_set(
    changes: tuple[str, ...],
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    as_json: bool,
) -> None:
    """Change settings, for example: ballast auto set cooldown_s=60 stops_per_pass=2"""
    values: dict[str, Any] = {}
    for change in changes:
        name, _, text = change.partition("=")
        try:
            values[name] = int(text)
        except ValueError:
            try:
                values[name] = float(text)
            except ValueError:
                values[name] = text
    client = _resolve_client("mutate", url, uds, token, timeout, as_json=as_json)
    _change_auto(client, values, as_json)


@auto.command("reset")
@click.argument("names", nargs=-1, metavar="[NAME...]")
@click.option("--all", "everything", is_flag=True, help="Every setting.")
@_connection_options
@json_option
def auto_reset(
    names: tuple[str, ...],
    everything: bool,
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    as_json: bool,
) -> None:
    """Forget changes: back to ballastd.toml or the defaults."""
    if bool(names) == everything:
        _fail(EXIT_INVALID, "invalid_arguments", "name settings, or use --all", as_json=as_json)
    client = _resolve_client("mutate", url, uds, token, timeout, as_json=as_json)
    _change_auto(client, dict.fromkeys(SETTINGS if everything else names), as_json)


@main.group()
def ownership() -> None:
    """How reservations say who they are for: thread, run and job.

    Changes apply at once and stay after a restart. They count more than [ownership]
    in ballastd.toml.
    """


def _human_ownership(found: dict[str, Any]) -> str:
    came = {"saved": "changed here", "config": "from ballastd.toml", "default": "default"}
    lines = [f"warning: {found['problem']}"] if found["problem"] else []
    for name, value in found["settings"].items():
        shown = ",".join(value) or "-" if isinstance(value, list) else str(value).lower()
        lines.append(f"  {name:<15} {shown}  ({came[found['sources'][name]]})")
    return "\n".join(lines)


def _change_ownership(client: BallastClient, values: dict[str, Any], as_json: bool) -> None:
    try:
        change = OwnershipChange.model_validate(values)
    except ValidationError as exc:
        problems = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
        _fail(EXIT_INVALID, "invalid_setting", "; ".join(problems), as_json=as_json)
    body = change.model_dump(mode="json", exclude_unset=True)
    found = _client_errors(as_json, lambda: _auto_call(client, "POST", "/ownership", body, as_json))
    _emit(as_json, found, lambda: _human_ownership(found))


@ownership.command("show")
@_connection_options
@json_option
def ownership_show(
    url: str | None, uds: str | None, token: str | None, timeout: float, as_json: bool
) -> None:
    """Show each setting and where it comes from."""
    client = _resolve_client("read", url, uds, token, timeout, as_json=as_json)
    found = _client_errors(as_json, lambda: _auto_call(client, "GET", "/ownership", None, as_json))
    _emit(as_json, found, lambda: _human_ownership(found))


@ownership.command("set")
@click.argument("changes", nargs=-1, required=True, metavar="NAME=VALUE...")
@_connection_options
@json_option
def ownership_set(
    changes: tuple[str, ...],
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    as_json: bool,
) -> None:
    """Change settings: ballast ownership set required=true thread_env=MY_ID,T3CODE_THREAD_ID"""
    values: dict[str, Any] = {}
    for change in changes:
        name, given, text = change.partition("=")
        if not given:
            _fail(EXIT_INVALID, "invalid_arguments", "use NAME=VALUE", as_json=as_json)
        if name.endswith("_env"):
            values[name] = [each for each in text.split(",") if each]
        else:
            values[name] = {"true": True, "false": False}.get(text, text)
    client = _resolve_client("mutate", url, uds, token, timeout, as_json=as_json)
    _change_ownership(client, values, as_json)


@ownership.command("reset")
@click.argument("names", nargs=-1, metavar="[NAME...]")
@click.option("--all", "everything", is_flag=True, help="Every setting.")
@_connection_options
@json_option
def ownership_reset(
    names: tuple[str, ...],
    everything: bool,
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    as_json: bool,
) -> None:
    """Forget changes: back to ballastd.toml or the defaults."""
    if bool(names) == everything:
        _fail(EXIT_INVALID, "invalid_arguments", "name settings, or use --all", as_json=as_json)
    client = _resolve_client("mutate", url, uds, token, timeout, as_json=as_json)
    chosen = OwnershipSettings.model_fields if everything else names
    _change_ownership(client, dict.fromkeys(chosen), as_json)


@auto.command("mode")
@click.argument("mode", type=click.Choice(["off", "balanced", "aggressive"]))
@_connection_options
@json_option
def auto_mode(
    mode: str, url: str | None, uds: str | None, token: str | None, timeout: float, as_json: bool
) -> None:
    """Turn Auto Optimise on or off, until the daemon stops."""
    client = _resolve_client("mutate", url, uds, token, timeout, as_json=as_json)
    body = {"mode": mode}
    done = _client_errors(
        as_json, lambda: _auto_call(client, "POST", "/optimise/auto", body, as_json)
    )
    _emit(as_json, done, lambda: f"Auto Optimise: {done['mode']}")


# -- run / reserve (held lease or reservation around a command) ------------------------


class _Renewer(threading.Thread):
    """Renews a lease/reservation every ``every_s`` until :meth:`finish`.

    The hold is declared lost (``on_lost``) when the daemon says it is gone
    (404/409/410), when the token is rejected (401/403: retrying cannot help),
    or, with ``ttl_s``, once no renewal has succeeded for ``ttl_s`` seconds of
    local monotonic time, so the daemon has certainly expired it. Transient
    failures are reported and retried; unexpected errors never kill the
    thread silently.
    """

    def __init__(
        self,
        client: BallastClient,
        path: str,
        owner: str,
        every_s: float,
        prog: str,
        *,
        ttl_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(name="ballast-renew", daemon=True)
        self._client = client
        self._path = path
        self._owner = owner
        self._every = every_s
        self._prog = prog
        self._ttl = ttl_s
        self._clock = clock
        # Measured after the hold was granted, so it is never earlier than the
        # daemon's own expiry: a local deadline past it means "certainly expired".
        self._last_ok = clock()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._lost: str | None = None
        self.on_lost: Callable[[], None] = lambda: None

    @property
    def lost(self) -> str | None:
        with self._lock:
            return self._lost

    def finish(self) -> str | None:
        """Stop renewing; return why the hold was lost *before* that, if it was.

        Atomic with respect to the renew thread: a renewal still in flight that
        fails afterwards (e.g. 404 because we just released) is not a loss.
        """
        with self._lock:
            self._stop_event.set()
            return self._lost

    def _lose(self, reason: str) -> None:
        with self._lock:
            if self._stop_event.is_set():
                return
            self._lost = reason
        self.on_lost()

    def _renew_once(self) -> str | None:
        """One renewal attempt; the loss reason if the hold is gone for good."""
        try:
            self._client.call("POST", self._path, {"owner": self._owner})
        except ApiError as exc:
            if exc.status in (401, 403, 404, 409, 410):
                return f"{exc.code}: {exc.message}"
            click.echo(f"ballast {self._prog}: renew failed: {exc}", err=True)
        except DaemonUnreachable as exc:
            click.echo(f"ballast {self._prog}: renew failed: {exc}", err=True)
        except Exception as exc:  # noqa: BLE001 - the renew thread must never die silently
            click.echo(
                f"ballast {self._prog}: renew failed unexpectedly: {type(exc).__name__}: {exc}",
                err=True,
            )
        else:
            self._last_ok = self._clock()
            return None
        if self._ttl is not None and self._clock() - self._last_ok >= self._ttl:
            return f"expired: no successful renewal for {self._ttl:g}s"
        return None

    def run(self) -> None:
        while not self._stop_event.wait(self._every):
            if (reason := self._renew_once()) is not None:
                self._lose(reason)
                return


def _check_intervals(as_json: bool, *values: float | None, what: str = "lease intervals") -> None:
    if any(x is not None and (not math.isfinite(x) or x <= 0) for x in values):
        _fail(
            EXIT_INVALID, "invalid_argument", f"{what} must be positive and finite", as_json=as_json
        )


def _refuse_json_with_command(as_json: bool, command: tuple[str, ...]) -> None:
    if as_json and command:
        _fail(
            EXIT_INVALID,
            "invalid_argument",
            "--json cannot be combined with COMMAND (stdout belongs to COMMAND)",
            as_json=True,
        )


def _finite_wait(_ctx: click.Context, _param: click.Parameter, value: float | None) -> float | None:
    if value is not None and not math.isfinite(value):
        raise click.BadParameter("must be a finite number of seconds")
    return value


_estimate_option = click.option(
    "--estimate",
    "estimate_s",
    type=click.FloatRange(min=0, min_open=True),
    default=None,
    callback=_finite_wait,
    metavar="SECONDS",
    help="How long the work will take, for the queue policy `shortest`.",
)


def _queue_options(func: _F) -> _F:
    wait = click.option(
        "--wait",
        "wait_s",
        type=click.FloatRange(min=0, max=60),
        default=None,
        callback=_finite_wait,
        help="Wait in the queue for up to this many seconds, for room and for memory pressure "
        "to pass, instead of failing at once.",
    )
    return wait(_estimate_option(func))


def _queue_up(
    client: BallastClient, body: dict[str, Any], wait_s: float | None, estimate_s: float | None
) -> None:
    """Only what was given: an older daemon refuses fields that it does not know."""
    if wait_s is not None:
        body["wait_s"] = wait_s
        client.timeout += wait_s
    if estimate_s is not None:
        body["estimate_s"] = estimate_s


@main.command()
@click.argument("workload")
@click.argument("command", nargs=-1, type=click.UNPROCESSED)
@click.option("--owner", default=None, help="Lease owner id (default: run-<pid>).")
@click.option("--ttl", "ttl_s", type=float, default=None, help="Hard lease TTL (seconds).")
@click.option("--idle-ttl", "idle_ttl_s", type=float, default=None, help="Idle TTL (seconds).")
@click.option(
    "--renew-every",
    type=click.FloatRange(min=0.05),
    default=None,
    help="Heartbeat period (default: idle TTL / 3, at most 10s).",
)
@_queue_options
@client_options("mutate")
@json_option
def run(
    client: BallastClient,
    workload: str,
    command: tuple[str, ...],
    owner: str | None,
    ttl_s: float | None,
    idle_ttl_s: float | None,
    renew_every: float | None,
    wait_s: float | None,
    estimate_s: float | None,
    as_json: bool,
) -> None:
    """Hold a lease on WORKLOAD while running COMMAND (argv, after --).

    Acquires the lease (the daemon starts the workload), runs COMMAND with
    BALLAST_LEASE_ID / BALLAST_WORKLOAD_ID set, renews the lease heartbeat and
    releases it when COMMAND exits or on SIGINT/SIGTERM. Without COMMAND the
    lease is held until SIGINT/SIGTERM. Exits with COMMAND's exit status.
    If neither the options nor the profile name a timer, the daemon ends a lease
    that is no longer renewed after `lease_idle_ttl_s` (`ballast advanced`), so
    a killed `ballast run` does not hold the memory for ever.
    `--json` cannot be combined with COMMAND. A workload's queue priority is
    that of its profile; `--priority` belongs to `ballast reserve`.
    """
    _check_intervals(as_json, ttl_s, idle_ttl_s, renew_every)
    _refuse_json_with_command(as_json, command)
    _fit_acquire_timeout(client, workload)
    owner = owner or f"run-{os.getpid()}"
    body: dict[str, Any] = {"workload": workload, "owner": owner}
    if ttl_s is not None:
        body["ttl_s"] = ttl_s
    if idle_ttl_s is not None:
        body["idle_ttl_s"] = idle_ttl_s
    _queue_up(client, body, wait_s, estimate_s)
    session = _LeaseSession(client, owner, body)
    raise SystemExit(session.run(command, renew_every=renew_every, as_json=as_json))


class _HeldSession:
    """Runs (or holds) under a lease or reservation; always releases it unless it was lost.

    SIGINT/SIGTERM handlers are installed *before* it is requested, so a signal
    that arrives while acquiring still releases it once it exists.
    """

    prog = "run"
    noun = "lease"

    def __init__(self, client: BallastClient, owner: str, body: dict[str, Any]) -> None:
        self.client = client
        self.owner = owner
        self.body = body
        self.held_id = ""
        self.renewer: _Renewer | None = None
        self.stop_holding = threading.Event()
        self.child: subprocess.Popen[bytes] | None = None
        self.received: list[int] = []

    # -- hooks -------------------------------------------------------------------

    def _acquire(self, as_json: bool) -> float:
        """Acquire (exit on failure), set ``held_id``; return the default renew period."""
        raise NotImplementedError

    def _resource(self) -> str:
        """API path of the held lease/reservation."""
        raise NotImplementedError

    def _env(self) -> dict[str, str]:
        raise NotImplementedError

    def _ttl(self) -> float | None:
        """Seconds without a successful renewal after which the daemon has expired it."""
        return None

    def _prepare(self, command: tuple[str, ...]) -> tuple[str, ...]:
        """The argv to run COMMAND with. Anything slow belongs here: nothing is held yet."""
        return command

    def _started(self, child: subprocess.Popen[bytes]) -> None:
        """COMMAND is running (and already receives forwarded signals)."""

    # -- mechanics ---------------------------------------------------------------

    def _say(self, message: str) -> None:
        click.echo(f"ballast {self.prog}: {message}", err=True)

    def _signal_child(self, signum: int) -> None:
        if self.child is None or self.child.poll() is not None:
            return
        if hostos.is_windows():
            # Popen.send_signal only knows SIGTERM/CTRL_* there; SIGINT raises ValueError.
            self.child.terminate()
        else:
            self.child.send_signal(signum)

    def _forward(self, signum: int, _frame: object) -> None:
        self.received.append(signum)
        self._signal_child(signum)
        self.stop_holding.set()

    def _lost(self) -> None:
        lost = self.renewer.lost if self.renewer is not None else None
        self._say(f"{self.noun} lost: {lost}")
        if self.child is not None and self.child.poll() is None:
            self.child.terminate()
        self.stop_holding.set()

    def _interrupted(self) -> int:
        return 128 + self.received[0] if self.received else 0

    def _execute(self, command: tuple[str, ...]) -> int:
        if not command:
            while not self.stop_holding.wait(0.5):
                pass
            return self._interrupted()
        env = {**os.environ, **self._env()}
        # Keep this check and Popen adjacent: COMMAND must not start once the lease is lost.
        if self.stop_holding.is_set() or (self.renewer and self.renewer.lost is not None):
            return self._interrupted() or EXIT_LEASE_LOST
        try:
            self.child = subprocess.Popen(list(command), env=env)  # noqa: S603 - user argv
        except OSError as exc:
            self._say(f"cannot execute {command[0]!r}: {exc}")
            return EXIT_NOT_EXECUTABLE
        # A signal or renewal failure can land inside Popen, before child is assigned.
        if self.stop_holding.is_set():
            self._signal_child(self.received[0] if self.received else signal.SIGTERM)
        self._started(self.child)
        rc = self.child.wait()
        return 128 - rc if rc < 0 else rc

    def _release(self) -> bool:
        try:
            self.client.call("DELETE", self._resource(), {"owner": self.owner})
        except (ApiError, DaemonUnreachable) as exc:
            self._say(f"release failed: {exc}")
            return False
        self._say(f"released {self.held_id}")
        return True

    def run(self, command: tuple[str, ...], *, renew_every: float | None, as_json: bool) -> int:
        previous = {s: signal.signal(s, self._forward) for s in (signal.SIGINT, signal.SIGTERM)}
        try:
            command = self._prepare(command)
            if self.received:  # nothing to release yet
                return self._interrupted()
            every = self._acquire(as_json)
            return self._hold(command, renew_every or every)
        finally:
            for s, handler in previous.items():
                signal.signal(s, handler)

    def _hold(self, command: tuple[str, ...], every: float) -> int:
        path = f"{self._resource()}/renew"
        renewer = self.renewer = _Renewer(
            self.client, path, self.owner, every, self.prog, ttl_s=self._ttl()
        )
        renewer.on_lost = self._lost
        code = 0
        try:
            if self.received:  # signalled while acquiring: release right away
                code = self._interrupted()
            else:
                renewer.start()
                code = self._execute(command)
        finally:
            lost = renewer.finish()
            if lost is None and not self._release():
                code = code or EXIT_UNAVAILABLE
            if renewer.is_alive():
                renewer.join(timeout=1.0)
        return EXIT_LEASE_LOST if lost is not None else code


_EVICTION_NOTICED_S = 10.0
"""``ballast run`` learns of an eviction when it renews, so it does that at least this often."""


class _LeaseSession(_HeldSession):
    prog = "run"
    noun = "lease"

    def __init__(self, client: BallastClient, owner: str, body: dict[str, Any]) -> None:
        super().__init__(client, owner, body)
        self.workload_id = ""
        self.idle_ttl_s: float | None = None

    def _acquire(self, as_json: bool) -> float:
        _warn_of_start(self.client, self.body["workload"])
        acquired = _client_errors(as_json, lambda: self.client.call("POST", "/leases", self.body))
        lease = acquired["lease"]
        self.workload_id = acquired["workload_id"]
        self.held_id = lease["lease_id"]
        idle = lease.get("idle_ttl_s")
        self.idle_ttl_s = float(idle) if idle else None
        if as_json:
            click.echo(json.dumps(acquired, sort_keys=True))
        self._say(f"acquired {self.held_id} for {self.workload_id}")
        longest = _EVICTION_NOTICED_S
        return longest if self.idle_ttl_s is None else min(self.idle_ttl_s / 3, longest)

    def _resource(self) -> str:
        return f"/leases/{quote_segment(self.held_id)}"

    def _env(self) -> dict[str, str]:
        return {"BALLAST_LEASE_ID": self.held_id, "BALLAST_WORKLOAD_ID": self.workload_id}

    def _ttl(self) -> float | None:
        return self.idle_ttl_s  # renewals reset the idle timer


#: ``ballast reserve`` renews every TTL/3, kept within these bounds (seconds).
RESERVE_RENEW_BOUNDS = (0.05, 60.0)


def default_renew_interval(ttl_s: float) -> float:
    """TTL / 3, clamped to :data:`RESERVE_RENEW_BOUNDS`, and never above TTL / 2.

    The lower bound only avoids busy renewal loops; it must never push the
    period up to (or past) the TTL, or the reservation would expire between
    renewals.
    """
    low, high = RESERVE_RENEW_BOUNDS
    return min(max(ttl_s / 3, low), high, ttl_s / 2)


#: How long ``ballast reserve`` waits for the daemon to accept its command's cgroup.
ATTRIBUTE_TIMEOUT_S = 15.0
CONTAINER_WAIT_S = 60.0
"""After this a reservation says that its container is not there yet, and goes on looking."""


_local_boot_id = hostos.local_boot_id


class _ReservationSession(_HeldSession):
    """Also attributes the reservation to COMMAND, so what it allocates is not held twice.

    COMMAND runs in a transient scope of its own, whose cgroup is reported to
    the daemon as soon as it exists. Where there are no such scopes (macOS, Linux
    without a systemd user manager) its PID is reported instead. If that is impossible
    too the command still runs, and the reservation is held in full, as we then say.
    """

    prog = "reserve"
    noun = "reservation"

    def __init__(
        self,
        client: BallastClient,
        owner: str,
        body: dict[str, Any],
        *,
        docker: DockerDriver | None = None,
        scoped: bool = True,
        boot_id: str | None = None,
    ) -> None:
        super().__init__(client, owner, body)
        self.reservation: dict[str, Any] = {}
        self.docker = docker
        self.scoped = docker is None and scoped and "cgroup" not in body and "pid" not in body
        self.boot_id = boot_id
        self.unit: str | None = None
        self.discovery: Path | None = None
        self.child_path: str | None = None

    def discover_docker(self, stack: ExitStack) -> None:
        if not self.scoped or not self.boot_id or not hostos.is_linux():
            return
        executable = shutil.which("docker")
        if executable is None:
            return
        try:
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ballast-")))
            self.child_path = docker_path(directory, executable)
        except OSError:
            return
        if self.child_path:
            self.discovery = directory

    def _acquire(self, as_json: bool) -> float:
        waits = self.body.get("wait_s")
        timeout = None if waits is None else self.client.timeout + waits
        created = _client_errors(
            as_json,
            lambda: self.client.call("POST", "/reservations", self.body, timeout=timeout),
        )
        res = self.reservation = created["reservation"]
        self.held_id = res["reservation_id"]
        if as_json:
            click.echo(json.dumps(created, sort_keys=True))
        evicted = created.get("evicted") or []
        note = f" (evicted {', '.join(evicted)})" if evicted else ""
        self._say(f"reserved {_gib(res['bytes'])} on {res['pool']} as {self.held_id}{note}")
        return default_renew_interval(float(res["ttl_s"]))

    def _unattributed(self, why: str) -> None:
        self._say(
            f"{self.held_id} is unattributed ({why}): it stays held in full, on top of "
            "whatever the command allocates"
        )

    def _prepare(self, command: tuple[str, ...]) -> tuple[str, ...]:
        if self.docker is not None:
            try:
                self.docker.reservation_scope(before_launch=True)
            except BallastError as exc:
                _fail(EXIT_INVALID, "invalid_argument", str(exc))
            return command
        # Finding out whether scopes work can take seconds, so do it before reserving.
        # A command that does not exist is not worth a scope: Popen reports it best.
        if self.scoped and command and shutil.which(command[0]) is not None:
            unit = new_unit()
            prefix = scope_prefix(unit)
            if prefix is not None:
                self.unit = unit
                return (*prefix, *command)
        return command

    def _started(self, child: subprocess.Popen[bytes]) -> None:
        if "cgroup" in self.body or "pid" in self.body:
            return
        if self.docker is not None:
            self._wait_for_container(child, self.docker)
            return
        if not self.scoped:
            self._unattributed("no scope requested")
            return
        group = (
            wait_for_scope(child.pid, self.unit, lambda: child.poll() is None)
            if self.unit is not None
            else None
        )
        if self.discovery and self._discover(child, self.discovery):
            return
        if self.unit is None:
            self._attribute_process(child)
            return
        if group is None:
            if child.poll() is None:
                self._unattributed("the command did not enter its scope")
            return
        self._attribute(child, {"cgroup": group}, group)

    def _attribute_process(self, child: subprocess.Popen[bytes]) -> None:
        """Without a scope. A PID says nothing on another host, so this needs the boot id."""
        if hostos.is_windows():
            self._unattributed("no transient systemd scope available here")
        elif self.boot_id is None:
            self._unattributed("this host's boot id cannot be read")
        elif not hostos.has_host_pids():
            self._unattributed("process IDs in this container are not those of the host")
        else:
            covers = "and what it starts" if hostos.is_macos() else "without its children"
            self._attribute(child, {"pid": child.pid}, f"process {child.pid} ({covers})")

    def _discover(self, child: subprocess.Popen[bytes], directory: Path) -> bool:
        from ballastd.drivers.docker import DockerDriver  # noqa: PLC0415

        marker = directory / "started"
        deadline = time.monotonic() + 0.25
        while not marker.exists() and child.poll() is None and time.monotonic() < deadline:
            if self.stop_holding.wait(0.02):
                return True
        try:
            marker.mkdir()
        except FileExistsError:
            pass
        except OSError:
            return False
        else:
            return False
        deadline = time.monotonic() + CONTAINER_WAIT_S
        while child.poll() is None and not self.stop_holding.is_set():
            try:
                fd = os.open(directory / "cid", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                try:
                    cid = os.read(fd, 66).strip()
                finally:
                    os.close(fd)
            except OSError:
                cid = b""
            if re.fullmatch(rb"[0-9a-f]{64}", cid):
                self._wait_for_container(child, DockerDriver(cid.decode(), timeout=3))
                return True
            if time.monotonic() >= deadline:
                self._unattributed("Docker has not started a container yet, still looking")
                deadline = math.inf
            self.stop_holding.wait(0.05)
        return True

    def _wait_for_container(self, child: subprocess.Popen[bytes], docker: DockerDriver) -> None:
        deadline = time.monotonic() + CONTAINER_WAIT_S
        while child.poll() is None and not self.stop_holding.is_set():
            try:
                group = docker.reservation_scope()
            except BallastError as exc:
                self._unattributed(str(exc))
                return
            if group is not None:
                self._attribute(child, {"cgroup": group}, group)
                return
            if time.monotonic() >= deadline:
                self._unattributed("the container has not started yet, still looking")
                deadline = math.inf
            self.stop_holding.wait(0.5)

    def _attribute(self, child: subprocess.Popen[bytes], target: dict[str, Any], name: str) -> None:
        body: dict[str, Any] = {"owner": self.owner, **target}
        if self.boot_id is not None:
            body["boot_id"] = self.boot_id
        try:
            self.client.call(
                "POST", f"{self._resource()}/attribution", body, timeout=ATTRIBUTE_TIMEOUT_S
            )
        except (ApiError, DaemonUnreachable) as exc:
            if child.poll() is None:  # else its scope is gone, and so is the question
                self._unattributed(str(exc))
        else:
            self._say(f"attributed {self.held_id} to {name}")

    def _resource(self) -> str:
        return f"/reservations/{quote_segment(self.held_id)}"

    def _ttl(self) -> float | None:
        ttl = self.reservation.get("ttl_s")
        return float(ttl) if ttl else None

    def _env(self) -> dict[str, str]:
        return {
            **({"PATH": self.child_path} if self.child_path else {}),
            "BALLAST_RESERVATION_ID": self.held_id,
            "BALLAST_RESERVATION_POOL": str(self.reservation.get("pool", "")),
            "BALLAST_RESERVATION_BYTES": str(self.reservation.get("bytes", "")),
        }


def parse_size(text: str) -> int:
    """``"12GiB"`` (IEC units) or a plain integer byte count; ``ValueError`` otherwise."""
    from ballastd.strict import MAX_BYTES, parse_byte_quantity  # noqa: PLC0415

    try:
        value: object = int(text) if text.isdigit() else parse_byte_quantity(text)
    except ValueError as exc:
        raise ValueError(f"invalid size {text!r}: {exc}") from None
    if not isinstance(value, int) or not 0 < value <= MAX_BYTES:
        raise ValueError(f"size must be a positive byte count such as 12GiB, got {text!r}")
    return value


def _reservation_docker(
    docker_container: str | None,
    command: tuple[str, ...],
    target: dict[str, Any],
    boot_id: str | None,
    as_json: bool,
) -> DockerDriver | None:
    if docker_container is None:
        return None
    if target or not command or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", docker_container):
        _fail(
            EXIT_INVALID,
            "invalid_argument",
            "--docker-container needs a valid name and COMMAND without --pid or --cgroup",
            as_json=as_json,
        )
    try:
        hostos.require_linux("--docker-container")
    except PlatformUnsupportedError as exc:
        _unsupported(exc, as_json=as_json)
    if not boot_id:
        _fail(EXIT_INVALID, "invalid_argument", "cannot verify local boot for Docker attribution")
    from ballastd.drivers.docker import DockerDriver  # noqa: PLC0415

    return DockerDriver(docker_container, timeout=3)


def _identity(
    client: BallastClient, given: dict[str, str | None], command: tuple[str, ...], as_json: bool
) -> dict[str, Any]:
    """The part of the request that says who it is for. Without the arguments of COMMAND,
    which can hold secrets."""

    def look() -> Detected | ValidationError:
        try:
            return find_identity(client, os.environ, given, command=command, pid=os.getpid())
        except ValidationError as exc:
            return exc

    found = _client_errors(as_json, look)
    if isinstance(found, ValidationError):
        places = {str(error["loc"][0]) for error in found.errors() if error["loc"]}
        names = ", ".join(sorted(places))
        _fail(
            EXIT_INVALID,
            "invalid_argument",
            f"{names}: has to be 1 to 512 printable ASCII characters without spaces",
            as_json=as_json,
        )
    for variable in found.problems:
        click.echo(f"ballast reserve: ignored {variable}: its value is no identifier", err=True)
    if found.identity is None:
        return {}
    return {"identity": found.identity.model_dump(mode="json", exclude_none=True)}


@main.command()
@click.argument("size")
@click.argument("command", nargs=-1, type=click.UNPROCESSED)
@click.option("--pool", default=None, help="Pool to reserve in (optional on single-pool hosts).")
@click.option("--owner", default=None, help="Reservation owner id (default: reserve-<pid>).")
@click.option(
    "--ttl",
    "ttl_s",
    type=float,
    default=300.0,
    show_default=True,
    help="Lifetime in seconds; renewed while held (max 86400).",
)
@click.option(
    "--renew-every",
    type=click.FloatRange(min=0.05),
    default=None,
    help="Renewal period (default: TTL / 3, between 0.05s and 60s).",
)
@click.option("--label", default=None, help="What the memory is for (shown in status).")
@click.option(
    "--no-evict",
    is_flag=True,
    help="Fail instead of evicting evictable workloads of priority 0 or lower.",
)
@click.option(
    "--cgroup",
    default=None,
    help="Attribute the memory to this cgroup v2 path on the daemon's host (e.g. "
    "/system.slice/render.service) instead of COMMAND.",
)
@click.option(
    "--pid",
    type=click.IntRange(1),
    default=None,
    help="Attribute the memory to this process instead of COMMAND: on macOS with everything "
    "it started, elsewhere without its children.",
)
@click.option(
    "--wait",
    "wait_s",
    type=click.FloatRange(min=0, max=60),
    default=None,
    callback=_finite_wait,
    help="Wait up to this many seconds for room and for memory pressure to pass, instead of "
    "failing at once.",
)
@click.option(
    "--priority",
    "queue_priority",
    type=click.IntRange(-1000, 1000),
    default=None,
    help="A higher one goes first in the queue, for the queue policy `priority`. It has no say "
    "in what is evicted.",
)
@_estimate_option
@click.option(
    "--docker-container",
    metavar="NAME",
    help="Measure the new local Docker container named NAME started by COMMAND (Linux).",
)
@click.option(
    "--scope/--no-scope",
    "scoped",
    default=True,
    envvar="BALLAST_SCOPE",
    show_default=True,
    help="Run COMMAND in a transient systemd user scope, so its memory is not counted "
    "twice (env BALLAST_SCOPE=0 turns it off).",
)
@click.option(
    "--thread",
    "thread_id",
    help="The agent thread it is for (default: BALLAST_OWNER_THREAD, then the variables of "
    "`ballast ownership show`, such as T3CODE_THREAD_ID).",
)
@click.option("--run-id", help="The run of that thread (default: BALLAST_OWNER_RUN).")
@click.option("--job-id", help="The job it is for (default: BALLAST_OWNER_JOB, then bcoord's).")
@client_options("mutate")
@json_option
def reserve(
    client: BallastClient,
    size: str,
    command: tuple[str, ...],
    pool: str | None,
    owner: str | None,
    ttl_s: float,
    renew_every: float | None,
    label: str | None,
    no_evict: bool,
    cgroup: str | None,
    pid: int | None,
    wait_s: float | None,
    queue_priority: int | None,
    estimate_s: float | None,
    docker_container: str | None,
    scoped: bool,
    thread_id: str | None,
    run_id: str | None,
    job_id: str | None,
    as_json: bool,
) -> None:
    """Reserve SIZE (e.g. 12GiB) of memory while running COMMAND (argv, after --).

    For work ballastd does not launch (renders, benchmarks): the reservation
    counts against the pool's headroom, so no lease or other reservation can
    take that memory meanwhile. Runs COMMAND with BALLAST_RESERVATION_ID set,
    renews the reservation and releases it when COMMAND exits or on
    SIGINT/SIGTERM. Without COMMAND it is held until SIGINT/SIGTERM. Exits
    with COMMAND's exit status (7 if the reservation was lost).

    COMMAND's memory is measured through its own systemd scope, on macOS through its
    process and what that starts (or --cgroup / --pid), and only what it does not use
    yet stays held. Where that is not
    possible the reservation is "unattributed" and held in full throughout.
    `--json` cannot be combined with COMMAND.
    """
    from ballastd.reservation import MAX_RESERVATION_TTL_S  # noqa: PLC0415
    from ballastd.strict import MIN_SECONDS  # noqa: PLC0415

    _check_intervals(as_json, ttl_s, renew_every, what="--ttl and --renew-every")
    _refuse_json_with_command(as_json, command)
    try:
        nbytes = parse_size(size)
    except ValueError as exc:
        _fail(EXIT_INVALID, "invalid_argument", str(exc), as_json=as_json)
    if ttl_s > MAX_RESERVATION_TTL_S:
        _fail(
            EXIT_INVALID,
            "invalid_argument",
            f"--ttl must be at most {MAX_RESERVATION_TTL_S:g}s (renewal keeps it alive)",
            as_json=as_json,
        )
    if ttl_s < MIN_SECONDS:
        _fail(
            EXIT_INVALID,
            "invalid_argument",
            f"--ttl must be at least {MIN_SECONDS:g}s",
            as_json=as_json,
        )
    if renew_every is not None and renew_every >= ttl_s:
        _fail(
            EXIT_INVALID,
            "invalid_argument",
            "--renew-every must be shorter than --ttl, or the reservation expires",
            as_json=as_json,
        )
    owner = owner or f"reserve-{os.getpid()}"
    body: dict[str, Any] = {"bytes": nbytes, "owner": owner, "ttl_s": ttl_s, "evict": not no_evict}
    optional = {
        "pool": pool,
        "label": label,
        "wait_s": wait_s,
        "queue_priority": queue_priority,
        "estimate_s": estimate_s,
    }
    body |= {name: value for name, value in optional.items() if value is not None}
    if cgroup is not None and pid is not None:
        _fail(
            EXIT_INVALID, "invalid_argument", "give at most one of --cgroup, --pid", as_json=as_json
        )
    boot_id = _local_boot_id()
    target: dict[str, Any] = {} if cgroup is None else {"cgroup": cgroup}
    if pid is not None:
        target = {"pid": pid}
    if target:
        body |= target
        if boot_id is not None:
            body["boot_id"] = boot_id
    docker = _reservation_docker(docker_container, command, target, boot_id, as_json)
    given = {"thread_id": thread_id, "run_id": run_id, "job_id": job_id}
    body |= _identity(client, given, command, as_json)
    session = _ReservationSession(
        client, owner, body, scoped=scoped, boot_id=boot_id, docker=docker
    )
    with ExitStack() as stack:
        if command:
            session.discover_docker(stack)
        raise SystemExit(session.run(command, renew_every=renew_every, as_json=as_json))


# -- lease (standing leases, no command) -------------------------------------------------


def _parse_timer(value: str | None, flag: str, *, as_json: bool) -> float | str | None:
    """``--ttl``/``--idle-ttl``: positive seconds, ``never``, or unset (profile default).

    Validated in the command (not a Click callback) so ``--json`` failures keep
    the ``{"error": ...}`` envelope on stdout, like ``run`` and ``reserve``.
    """
    if value is None or value == "never":
        return value
    try:
        seconds = float(value)
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds) or seconds <= 0:
        _fail(
            EXIT_INVALID,
            "invalid_argument",
            f"{flag} must be a positive, finite number of seconds or 'never', got {value!r}",
            as_json=as_json,
        )
    return seconds


def default_cli_owner() -> str:
    """``cli-<user>``: a stable lease owner for the invoking user (valid identifier)."""
    import getpass  # noqa: PLC0415

    try:
        user = getpass.getuser()
    except (OSError, KeyError, ImportError):
        user = ""
    slug = re.sub(r"[^a-z0-9._-]+", "-", user.lower()).strip("-._")
    return f"cli-{slug}"[:63] if slug else "cli"


def _fit_acquire_timeout(client: BallastClient, workload: str) -> None:
    """Without an explicit ``--timeout``, wait as long as the daemon may take to acquire.

    A slow model load (readiness probe up to ``startup_timeout_s``) must not
    make the client give up on a request the daemon is still serving. The
    daemon publishes the bound per profile (``acquire_timeout_s``); an older
    daemon or an unknown profile keeps the default (the POST reports the error).
    """
    ctx = click.get_current_context(silent=True)
    if ctx is None or ctx.get_parameter_source("timeout") is not click.core.ParameterSource.DEFAULT:
        return
    budget = profile_acquire_timeout(client, workload)
    if budget is not None:
        client.timeout = max(client.timeout, budget)


def _warn_of_start(client: BallastClient, workload: str) -> None:
    """Say before the start what ``ballast plan`` would: a failed one can take minutes. If it
    cannot be asked, the start itself reports the error."""
    try:
        plan = client.call("POST", "/plan", {"workload": workload})
    except (ApiError, DaemonUnreachable, ValueError):
        return
    if warning := plan.get("startup_warning"):
        click.echo(f"warning: {warning}", err=True)


def _expires(lease: dict[str, Any]) -> str:
    exp = lease.get("expires_in_s")
    return "never" if exp is None else f"{exp:.0f}s"


def _lease_line(lease: dict[str, Any]) -> str:
    return (
        f"{lease['lease_id']:<24} {lease['workload_id']:<30} {lease['state']:<9} "
        f"owner={lease['owner']} expires_in={_expires(lease)}"
    )


@main.group()
def lease() -> None:
    """Standing workload leases: acquire, renew, release and list (no wrapped command).

    Unlike `ballast run`, a lease acquired here outlives this command: the
    workload keeps running until the lease is released, expires, or the
    operator stops it. Owner defaults to cli-<your user name> for every
    subcommand, so the same user can renew and release what it acquired.
    """


_OWNER_HELP = "Lease owner id (default: cli-<user>)."


@lease.command("acquire")
@click.argument("workload")
@click.option("--owner", default=None, help=_OWNER_HELP)
@click.option(
    "--ttl",
    "ttl_s",
    metavar="SECONDS|never",
    default=None,
    help="Hard lifetime in seconds, or 'never'. Default: the profile's ttl_s (none unless "
    "configured).",
)
@click.option(
    "--idle-ttl",
    "idle_ttl_s",
    metavar="SECONDS|never",
    default=None,
    help="Expire after this many seconds without `lease renew`, or 'never'. Default: the "
    "profile's idle_ttl_s.",
)
@_queue_options
@_connection_options
@json_option
def lease_acquire(
    workload: str,
    owner: str | None,
    ttl_s: str | None,
    idle_ttl_s: str | None,
    wait_s: float | None,
    estimate_s: float | None,
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    as_json: bool,
) -> None:
    """Start WORKLOAD (evicting if needed) and hold a standing lease on it.

    Blocks until the workload is running, i.e. its readiness probe passed
    (`starting` until then; see `ballast status`), or the start failed.
    `--ttl never --idle-ttl never` gives a lease that never expires, whatever
    the profile's defaults; omitting both uses the profile's, or none if it
    has none, as nobody renews this lease. Without an
    explicit --timeout the client waits as long as the daemon may take for
    this profile (its startup_timeout_s plus admission), so slow model loads
    are not cut short. Release with `ballast lease release LEASE_ID`.
    """
    ttl = _parse_timer(ttl_s, "--ttl", as_json=as_json)
    idle_ttl = _parse_timer(idle_ttl_s, "--idle-ttl", as_json=as_json)
    client = _resolve_client("mutate", url, uds, token, timeout, as_json=as_json)
    _fit_acquire_timeout(client, workload)
    body: dict[str, Any] = {"workload": workload, "owner": owner or default_cli_owner()}
    if ttl is not None:
        body["ttl_s"] = ttl
    if idle_ttl is not None:
        body["idle_ttl_s"] = idle_ttl
    unnamed = ttl is None and idle_ttl is None
    if unnamed and _client_errors(as_json, lambda: names_no_timer(client, workload)):
        body["idle_ttl_s"] = "never"
    _queue_up(client, body, wait_s, estimate_s)
    _warn_of_start(client, workload)
    data = _client_errors(as_json, lambda: client.call("POST", "/leases", body))

    def human() -> str:
        held = data["lease"]
        evicted = data.get("evicted") or []
        note = f"; evicted {', '.join(evicted)}" if evicted else ""
        return (
            f"acquired {held['lease_id']} for {data['workload_id']} "
            f"(state={held['state']} owner={held['owner']} expires_in={_expires(held)}{note})"
        )

    _emit(as_json, data, human)


@lease.command("renew")
@click.argument("lease_id")
@click.option("--owner", default=None, help=_OWNER_HELP)
@client_options("mutate")
@json_option
def lease_renew(client: BallastClient, lease_id: str, owner: str | None, as_json: bool) -> None:
    """Heartbeat LEASE_ID: resets its idle timer (a hard --ttl is not extended)."""
    body = {"owner": owner or default_cli_owner()}
    data = _client_errors(
        as_json, lambda: client.call("POST", f"/leases/{quote_segment(lease_id)}/renew", body)
    )
    _emit(as_json, data, lambda: f"renewed {_lease_line(data)}")


@lease.command("release")
@click.argument("lease_id")
@click.option("--owner", default=None, help=_OWNER_HELP)
@click.option(
    "--wait/--no-wait",
    default=True,
    show_default=True,
    help="Wait until the workload's release is verified (memory credited back).",
)
@client_options("mutate")
@json_option
def lease_release(
    client: BallastClient, lease_id: str, owner: str | None, wait: bool, as_json: bool
) -> None:
    """Release LEASE_ID: the workload is stopped, then credited after verified release."""
    body = {"owner": owner or default_cli_owner(), "wait": wait}
    data = _client_errors(
        as_json, lambda: client.call("DELETE", f"/leases/{quote_segment(lease_id)}", body)
    )
    _emit(
        as_json,
        data,
        lambda: f"released {lease_id}: workload {data['workload_id']} is {data['state']}",
    )


@lease.command("list")
@client_options("read")
@json_option
def lease_list(client: BallastClient, as_json: bool) -> None:
    """List active leases (id, workload, state, owner, expiry)."""
    data = _client_errors(as_json, lambda: client.call("GET", "/leases"))

    def human() -> str:
        return "\n".join([f"leases: {len(data)}", *(f"  {_lease_line(x)}" for x in data)])

    _emit(as_json, data, human)


@main.command()
@click.option("--fleet", is_flag=True, help="Also of the linked machines, in one order.")
@client_options("read")
@json_option
def queue(client: BallastClient, fleet: bool, as_json: bool) -> None:
    """Show who waits for memory, the next one first.

    `ballast advanced set queue_policy=NAME` changes the order.
    """
    if fleet:
        found = _client_errors(as_json, lambda: client.call("GET", "/fleet/queue"))
    else:
        status = _client_errors(as_json, lambda: client.call("GET", "/status"))
        found = status.get("queue") or {"policy": DEFAULT_POLICY, "waiting": []}
    lines = _queue_lines(found)
    lines += [f"  not known: {name}" for name in found.get("unknown", ())]
    _emit(as_json, found, lambda: "\n".join(lines))


@main.command()
@client_options("read")
@json_option
def reservations(client: BallastClient, as_json: bool) -> None:
    """List active memory reservations."""
    data = _client_errors(as_json, lambda: client.call("GET", "/reservations"))

    def human() -> str:
        lines = [f"reservations: {len(data)}"]
        lines += [f"  {_reservation_line(r)}" for r in data]
        return "\n".join(lines)

    _emit(as_json, data, human)


def _human_drain(data: dict[str, Any]) -> str:
    leases = data.get("released_leases") or []
    reservations = data.get("released_reservations") or []
    stopped = data.get("stopped_workloads") or []
    errors = data.get("errors") or []
    lines = [
        f"drained: {len(leases)} lease(s), {len(reservations)} reservation(s); "
        f"stopped {len(stopped)} workload(s) with verified release"
    ]
    lines += [
        f"  lease {x['lease_id']} (workload {x['workload_id']}, owner {x['owner']})" for x in leases
    ]
    lines += [f"  reservation {rid}" for rid in reservations]
    if errors:
        lines.append(f"errors: {len(errors)}")
        lines += [f"  {e['kind']} {e['id']}: {e['code']}: {e['message']}" for e in errors]
    else:
        lines.append("drain: ok")
    return "\n".join(lines)


@main.command()
@click.option(
    "--close",
    is_flag=True,
    help="Keep refusing new leases and reservations until the daemon restarts.",
)
@client_options("mutate")
@json_option
def drain(client: BallastClient, close: bool, as_json: bool) -> None:
    """Release ALL reservations and stop ALL leased workloads (verified release).

    The clean teardown for a daemon whose service uses KillMode=process: running
    workloads otherwise outlive a service stop. Exits 1 if anything could not
    be released.
    """
    data = _client_errors(as_json, lambda: client.call("POST", "/drain", {"close": close}))
    _emit(as_json, data, lambda: _human_drain(data))
    if data.get("errors"):
        raise SystemExit(EXIT_FAILED)


# -- init / doctor / calibrate ---------------------------------------------------------


@main.command()
@click.option("--detect", is_flag=True, help="Detect pools/GPUs on this host (read-only).")
@click.option(
    "--output",
    "-o",
    type=click.Path(path_type=Path),
    default=None,
    help="Write here (default: stdout).",
)
@click.option("--force", is_flag=True, help="Overwrite an existing --output file.")
@click.option(
    "--driver",
    type=click.Choice(["process", "demo", "fake"]),
    default="process",
    show_default=True,
    help="Workload driver ('demo' needs Linux).",
)
@click.option("--state-dir", default="state", show_default=True)
@click.option(
    "--include-integrated-gpus",
    is_flag=True,
    help="Advanced override: with --detect, also make a VRAM pool for an integrated GPU, "
    "whose memory is system RAM (Windows).",
)
@click.option("--proc-root", type=click.Path(path_type=Path), default=Path("/proc"), hidden=True)
@click.option("--sys-root", type=click.Path(path_type=Path), default=Path("/sys"), hidden=True)
def init(
    detect: bool,
    output: Path | None,
    force: bool,
    driver: str,
    state_dir: str,
    include_integrated_gpus: bool,
    proc_root: Path,
    sys_root: Path,
) -> None:
    """Generate a starter ballastd.toml (validated before it is written)."""
    from ballastd.delegation import user_delegation_available  # noqa: PLC0415
    from ballastd.hostsetup import detected_config, render_config  # noqa: PLC0415
    from ballastd.probes import HardwareDetector  # noqa: PLC0415
    from ballastd.topology import Topology  # noqa: PLC0415

    if output is not None and output.exists() and not force:
        _fail(EXIT_INVALID, "output_exists", f"refusing to overwrite {output} (use --force)")
    try:
        if detect:
            report = HardwareDetector(
                proc_root, sys_root, include_integrated=include_integrated_gpus
            ).detect()
            delegated = report.cgroup_v2 and user_delegation_available(
                sys_root / "fs/cgroup", hostos.getuid("init --detect")
            )
            text = detected_config(
                report,
                state_dir=state_dir,
                driver=driver,
                cgroup_parent="auto" if delegated and driver == "process" else None,
            )
        else:
            text = render_config(
                Topology.unified(capacity_bytes=64 * _GIB, floor_bytes=0),
                state_dir=state_dir,
                driver=driver,
                header=[
                    "EXAMPLE ballastd configuration (64 GiB unified memory host).",
                    "Run `ballast init --detect` to generate one for this host.",
                ],
            )
    except BallastError as exc:
        _fail(EXIT_FAILED, exc.code, str(exc))
    if output is None:
        click.echo(text, nl=False)
        return
    mode = "w" if force else "x"
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with output.open(mode, encoding="utf-8") as fh:
            fh.write(text)
    except FileExistsError:
        _fail(EXIT_INVALID, "output_exists", f"refusing to overwrite {output} (use --force)")
    click.echo(f"wrote {output}", err=True)


@main.command()
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    envvar="BALLASTD_CONFIG",
    default=None,
    help="Also check this ballastd.toml, incl. its cgroup_parent (env BALLASTD_CONFIG).",
)
@click.option("--state", "state_path", type=click.Path(path_type=Path), default=None)
@click.option("--proc-root", type=click.Path(path_type=Path), default=Path("/proc"), hidden=True)
@click.option("--sys-root", type=click.Path(path_type=Path), default=Path("/sys"), hidden=True)
@json_option
def doctor(
    config_path: Path | None,
    state_path: Path | None,
    proc_root: Path,
    sys_root: Path,
    as_json: bool,
) -> None:
    """Read-only host checks: UMA/GPUs, PSI, cgroup v2, dmem, permissions, config, state."""
    from ballastd.doctor import run_doctor  # noqa: PLC0415
    from ballastd.probes import HardwareDetector  # noqa: PLC0415

    report = run_doctor(
        HardwareDetector(proc_root, sys_root),
        config_path=config_path,
        state_path=state_path,
        proc_root=proc_root,
        cgroup_root=sys_root / "fs/cgroup",
    )

    def human() -> str:
        marks = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL"}
        lines = [f"[{marks[c.status.value]}] {c.name}: {c.detail}" for c in report.checks]
        lines.append("doctor: " + ("ok" if report.ok else "FAILED"))
        return "\n".join(lines)

    _emit(as_json, report.to_json(), human)
    if not report.ok:
        raise SystemExit(EXIT_FAILED)


@main.command()
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Calibrate the configured topology (default: detected).",
)
@click.option("--samples", type=click.IntRange(1, 3600), default=5, show_default=True)
@click.option("--interval", type=click.FloatRange(0.0, 60.0), default=1.0, show_default=True)
@click.option(
    "--cgroup",
    default=None,
    help="Also measure a workload cgroup's peak use, incl. unified-memory GPU allocations "
    "(e.g. /ballast/x). Sample while it is under its heaviest load.",
)
@json_option
def calibrate(
    config_path: Path | None, samples: int, interval: float, cgroup: str | None, as_json: bool
) -> None:
    """Sample memory (read-only) and recommend safety floors and workload charges."""
    from ballastd.hostsetup import calibrate as run_calibration  # noqa: PLC0415
    from ballastd.probes import HardwareDetector  # noqa: PLC0415

    if not hostos.is_linux():
        _fail(
            EXIT_INVALID,
            "platform_unsupported",
            f"calibrate samples /proc and cgroup v2 and needs Linux, not {sys.platform}; "
            + hostos.CLIENT_HINT,
            as_json=as_json,
        )
    if not math.isfinite(interval):
        _fail(EXIT_INVALID, "invalid_argument", "interval must be finite", as_json=as_json)
    configured = (
        _load_config_or_exit(config_path, as_json=as_json).topology if config_path else None
    )
    try:
        topology = configured or HardwareDetector().detect().topology
        result = run_calibration(
            topology, samples=samples, interval_s=interval, cgroup=cgroup, configured=configured
        )
    except BallastError as exc:
        _fail(EXIT_FAILED, exc.code, str(exc), as_json=as_json)

    def human() -> str:
        lines = [f"calibration over {samples} sample(s), {interval:g}s apart:"]
        for p in result.pools:
            lines.append(
                f"  {p.pool:<14} available "
                f"{_gib(p.min_available_bytes)}..{_gib(p.max_available_bytes)}"
                f" -> recommended floor_bytes = {p.recommended_floor_bytes} "
                f"({_gib(p.recommended_floor_bytes)}; configured {_gib(p.configured_floor_bytes)})"
            )
        if result.psi_some_avg10_max is not None:
            lines.append(f"  psi some.avg10 max: {result.psi_some_avg10_max}")
        if result.recommended_charge_bytes is not None:
            lines.append(
                f"  {cgroup}: peak {_gib(result.cgroup_peak_bytes)} (working set "
                f"{_gib(result.cgroup_working_set_bytes)} + unified-memory GPU "
                f"{_gib(result.cgroup_gpu_bytes)}) -> recommended charge "
                f"{result.recommended_charge_bytes} ({_gib(result.recommended_charge_bytes)})"
            )
        if result.gpu_problem is not None:
            lines.append(f"  WARNING: GPU memory may be missing: {result.gpu_problem}")
        return "\n".join(lines)

    _emit(as_json, result.to_json(), human)


@dataclass(frozen=True)
class _BenchContext:
    """Settings, pools and safety floors for ``bench`` and ``tune``, and where they came from."""

    settings: AdvancedSettings
    source: str
    topology: Topology | None
    """``None``: no configuration was found, so the pools are detected when they are needed."""
    pools: Mapping[str, PoolNow]
    """What is configured for each pool that is known."""


def _is_here(client: BallastClient) -> bool:
    host = urlsplit(client.target).hostname
    return client.target.startswith("unix:") or host in ("127.0.0.1", "localhost", "::1")


def _daemon_settings(client: BallastClient) -> tuple[AdvancedSettings, dict[str, PoolNow]]:
    """Its settings and pools. An older daemon, which does not tell its interval, is a
    :class:`KeyError`: a guess could be shorter than what is in force."""
    from ballastd.bench.tune import pools_now  # noqa: PLC0415

    found = client.call("GET", "/settings/advanced")
    values = {e["name"]: e["value"] for e in found["settings"]}
    if "sweep_interval_s" not in values:
        raise KeyError("sweep_interval_s")
    pools = client.call("GET", "/status")["pools"]
    now = pools_now(
        {pool["pool"]: int(pool["floor_bytes"]) for pool in pools},
        {domain: pool["pool"] for pool in pools for domain in pool["domains"]},
        [profile["charges"] for profile in client.call("GET", "/profiles")],
    )
    return AdvancedSettings.model_validate(values), now


def _bench_context(
    config_path: Path | None, client: BallastClient, changes: tuple[str, ...], as_json: bool
) -> _BenchContext:
    """From ``config_path``; else the daemon of this machine; else the user's configuration file;
    else the defaults. ``changes`` count more, for this command only."""
    from ballastd.bench.tune import configured_pools  # noqa: PLC0415

    usual = user_config_dir() / CONFIG_FILENAME
    file = config_path or (usual if usual.is_file() else None)
    config = None if file is None else _load_config_or_exit(file, as_json=as_json)
    topology = None if config is None else config.topology
    settings, source = AdvancedSettings(), "the defaults"
    pools = {} if config is None else configured_pools(config)
    if config is not None:
        book = AdvancedBook(config.advanced, Path(config.state_dir))
        settings, source = book.current, f"{file} and what was saved for it"
    if config_path is None and _is_here(client):
        try:
            settings, pools = _daemon_settings(client)
            source = f"the daemon at {client.target}"
        except (ApiError, DaemonUnreachable, ValueError, KeyError, TypeError) as exc:
            if not isinstance(exc, DaemonUnreachable):
                _warn(f"the daemon at {client.target} did not tell its settings: using {source}")
    settings = _with_changes(settings, changes, as_json)
    return _BenchContext(settings, source, topology, pools)


def _with_changes(
    settings: AdvancedSettings, changes: tuple[str, ...], as_json: bool
) -> AdvancedSettings:
    values = _setting_values(changes)
    if other := [name for name in values if not name.startswith(("bench_", "tune_"))]:
        message = f"{', '.join(other)}: --set takes bench_* and tune_* only"
        _fail(EXIT_INVALID, "invalid_setting", message, as_json=as_json)
    try:
        return AdvancedSettings.model_validate({**settings.model_dump(), **values})
    except ValidationError as exc:
        _fail(EXIT_INVALID, "invalid_setting", _setting_problems(exc), as_json=as_json)


def _bench_errors(as_json: bool, func: Callable[[], _T]) -> _T:
    try:
        return func()
    except BallastError as exc:
        code = EXIT_FAILED if isinstance(exc, BenchFailed) else EXIT_INVALID
        _fail(code, exc.code, str(exc), as_json=as_json)


def _run_bench(context: _BenchContext, as_json: bool) -> tuple[BenchResult, Path]:
    from ballastd.bench.measure import BenchJob, run_bench  # noqa: PLC0415
    from ballastd.probes import HardwareDetector  # noqa: PLC0415

    def measure() -> tuple[BenchResult, Path]:
        topology = context.topology or HardwareDetector().detect().topology
        job = BenchJob(settings=context.settings, topology=topology)
        return run_bench(job, lambda text: click.echo(f"ballast bench: {text}", err=True))

    return _bench_errors(as_json, measure)


_FIGURES = {
    "memory_read": "read free memory",
    "gpu_read": "read GPU memory",
    "sweep": "one look of the daemon at all memory",
    "daemon_start": "start a daemon until it is ready",
    "get_health": "GET /health",
    "get_ready": "GET /ready",
    "get_status": "GET /status",
    "get_profiles": "GET /profiles",
    "post_plan": "POST /plan (a decision)",
    "admit": "admit and start (fake driver)",
    "release": "stop and verify (fake driver)",
    "reserve": "reserve memory",
    "release_reservation": "release a reservation",
}


def _with_home(path: Path) -> Path:
    try:
        return path.expanduser()
    except RuntimeError:
        return path


def _without_home(path: Path) -> str:
    """With ``~`` for your own home folder, whose path tells your name."""
    try:
        return str(Path("~") / path.relative_to(Path.home()))
    except (ValueError, RuntimeError):
        return str(path)


def _human_bench(result: BenchResult, folder: str, source: str) -> str:
    here = result.machine
    lines = [
        f"{here.system} {here.architecture}, {here.cpus} CPUs, {here.memory_gib} GiB, "
        f"ballastd {result.version}, {result.duration_s:.1f} s",
        f"  {'milliseconds':<38} {'median':>9} {'p95':>9} {'highest':>9} {'n':>5}",
    ]
    lines += [
        f"  {_FIGURES[f.name]:<38} {f.p50_ms:>9.2f} {f.p95_ms:>9.2f} {f.highest_ms:>9.2f} "
        f"{f.count:>5}"
        for f in result.figures
    ]
    lines += [
        f"  {span.pool}: {_gib(span.lowest_bytes)} to {_gib(span.highest_bytes)} free of "
        f"{_gib(span.capacity_bytes)}"
        for span in result.pools
    ]
    if result.commit is not None:
        low, high = _gib(result.commit.lowest_bytes), _gib(result.commit.highest_bytes)
        lines.append(
            f"  commit limit: {low} to {high} free of {_gib(result.commit.capacity_bytes)}"
        )
    lines += [f"  NOT COMPLETE: {problem}" for problem in result.problems]
    lines += [f"settings from {source}", f"kept in {folder}", "next: ballast tune"]
    return "\n".join(lines)


def _bench_options(func: _F) -> _F:
    for option in reversed(
        (
            click.option(
                "--config",
                "config_path",
                type=click.Path(path_type=Path),
                default=None,
                help="Use the pools and settings of this ballastd.toml. Default: the settings of "
                "the daemon on this machine, and the pools of your own ballastd.toml, else what "
                "is detected.",
            ),
            click.option(
                "--set",
                "changes",
                multiple=True,
                metavar="NAME=VALUE",
                help="Another value of a bench_* or tune_* setting, this time only. "
                "`ballast advanced show` lists them.",
            ),
            _connection_options,
            json_option,
        )
    ):
        func = option(func)
    return func


@main.command()
@_bench_options
def bench(
    config_path: Path | None,
    changes: tuple[str, ...],
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    as_json: bool,
) -> None:
    """Measure how fast ballastd is on this machine. Touches no workload.

    It reads the memory a few times, and times a private daemon that launches nothing. Raw data
    and the result are kept in a new folder outside the repository. Exits 1 if a part failed.
    """
    client = _resolve_client("read", url, uds, token, timeout, as_json=as_json)
    context = _bench_context(config_path, client, changes, as_json)
    result, folder = _run_bench(context, as_json)
    shown = _without_home(folder)
    data = {**result.model_dump(mode="json"), "folder": shown}
    _emit(as_json, data, lambda: _human_bench(result, shown, context.source))
    if not result.complete:
        raise SystemExit(EXIT_FAILED)


def _human_tune(plan: TunePlan, *, applied: bool) -> str:
    def shown(unit: str, value: float) -> str:
        return _setting_text({"unit": unit}, value)

    lines = [f"from {plan.run_id}"]
    lines += [
        f"  {'changed' if applied else 'change'} {c.name}: {shown(c.unit, c.current)} -> "
        f"{shown(c.unit, c.proposed)}  ({c.why})"
        for c in plan.changes
    ]
    lines += [f"  keep {k.name}  ({k.why})" for k in plan.kept]
    for a in plan.advice:
        now = "not known" if a.current is None else _gib(a.current)
        lines += [
            f"  by hand, floor of pool {a.pool}: {now} -> {_gib(a.proposed)}  ({a.why})",
            f"    in ballastd.toml, then restart the daemon: {a.line}",
        ]
    if applied:
        lines.append("applied. Undo: ballast advanced reset NAME")
    elif plan.changes:
        lines.append("nothing was changed. To apply it: ballast tune --apply")
    else:
        lines.append("no setting needs a change")
    return "\n".join(lines)


def _tune_result(
    context: _BenchContext, run_id: str | None, file: Path | None, as_json: bool
) -> BenchResult:
    from ballastd.bench.result import (  # noqa: PLC0415
        latest_run,
        load_run,
        output_folder,
        read_result,
    )

    def find() -> BenchResult | None:
        if file is not None:
            return read_result(_with_home(file))
        folder = output_folder(context.settings.bench_output_dir)
        if run_id is not None:
            return load_run(folder, run_id)
        try:
            return latest_run(folder)
        except BenchResultMissing:
            return None

    return _bench_errors(as_json, find) or _run_bench(context, as_json)[0]


@main.command()
@click.option("--run", "run_id", default=None, help="Use this benchmark. Default: the newest.")
@click.option(
    "--result",
    "file",
    type=click.Path(path_type=Path),
    default=None,
    help="Use this result.json, or the folder it is in.",
)
@click.option("--apply", "apply_it", is_flag=True, help="Change the settings of the daemon.")
@_bench_options
def tune(
    run_id: str | None,
    file: Path | None,
    apply_it: bool,
    config_path: Path | None,
    changes: tuple[str, ...],
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    as_json: bool,
) -> None:
    """Propose settings for this machine from a benchmark, and say why.

    Changes nothing without --apply. That needs the daemon, which checks the proposal again and
    refuses it if it is another one by now. Runs a benchmark first if there is none. A proposal is
    only ever more careful than what is set. Safety floors are advice: you change them yourself.
    """
    if (run_id and file) or (apply_it and (file or changes or config_path)):
        message = (
            "--apply uses the settings and results of the daemon: not with --result, --set or "
            "--config"
            if apply_it
            else "--run and --result exclude each other"
        )
        _fail(EXIT_INVALID, "invalid_arguments", message, as_json=as_json)
    role: Role = "mutate" if apply_it else "read"
    client = _resolve_client(role, url, uds, token, timeout, as_json=as_json)
    if apply_it:
        plan = _apply_tuning(client, run_id, as_json)
    else:
        plan = _local_plan(
            _bench_context(config_path, client, changes, as_json), run_id, file, as_json
        )
    data = {**plan.model_dump(mode="json"), "applied": apply_it and bool(plan.changes)}
    _emit(as_json, data, lambda: _human_tune(plan, applied=bool(data["applied"])))


def _local_plan(
    context: _BenchContext, run_id: str | None, file: Path | None, as_json: bool
) -> TunePlan:
    from ballastd.bench.result import machine_class  # noqa: PLC0415
    from ballastd.bench.tune import propose  # noqa: PLC0415

    result = _tune_result(context, run_id, file, as_json)
    return _bench_errors(
        as_json,
        lambda: propose(
            result,
            context.settings,
            context.pools,
            here=machine_class(),
            at=datetime.now(UTC),
        ),
    )


def _apply_tuning(client: BallastClient, run_id: str | None, as_json: bool) -> TunePlan:
    """The daemon plans and applies: it has the settings, and only its own machine's results."""
    from ballastd.bench.tune import TunePlan  # noqa: PLC0415

    asked = {} if run_id is None else {"run_id": run_id}

    def ask() -> TunePlan:
        try:
            plan = TunePlan.model_validate(client.call("POST", "/tune/plan", asked))
            chosen = {"run_id": plan.run_id, "plan_id": plan.plan_id}
            if plan.changes:
                client.call("POST", "/tune/apply", chosen)
        except ApiError as exc:
            if exc.code != "not_found" and exc.status != 405:
                raise
            _fail(EXIT_REFUSED, "not_supported", "this daemon is too old for this", as_json=as_json)
        return plan

    plan: TunePlan = _client_errors(as_json, ask)
    return plan


# -- mcp -------------------------------------------------------------------------------


@main.group(invoke_without_command=True)
@click.option(
    "--transport",
    type=click.Choice(["stdio", "streamable-http"]),
    default="stdio",
    show_default=True,
)
@_connection_options
@click.option(
    "--token-env",
    default=None,
    help="Read the daemon bearer token from this env var instead (overrides --token; "
    "if it is unset or empty, the usual mutate-role resolution applies, except that a name "
    "of your own never gives the tokens of other variables to another daemon).",
)
@click.option("--no-token", is_flag=True, help="Send no token, whatever the environment has.")
@click.option(
    "--host", default="127.0.0.1", show_default=True, help="streamable-http bind address."
)
@click.option("--port", type=click.IntRange(0, 65535), default=7434, show_default=True)
@click.option("--read-token-env", default="BALLASTD_READ_TOKEN", show_default=True)
@click.option("--mutate-token-env", default="BALLASTD_MUTATE_TOKEN", show_default=True)
def mcp(
    transport: str,
    url: str | None,
    uds: str | None,
    token: str | None,
    token_env: str | None,
    no_token: bool,
    timeout: float,
    host: str,
    port: int,
    read_token_env: str,
    mutate_token_env: str,
) -> None:
    """MCP server for agents; tools proxy to the running daemon.

    The daemon also serves MCP itself at /mcp (streamable HTTP). Run
    `ballast mcp config --client ...` for a client configuration snippet.
    The daemon endpoint and token resolve like any mutating command (see
    `ballast drain --help`); --token-env, when its variable is set, wins.
    """
    if click.get_current_context().invoked_subcommand is not None:
        return  # e.g. `mcp config`: needs no daemon client
    if token_env is not None and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", token_env) is None:
        _fail(EXIT_INVALID, "invalid_argument", f"invalid --token-env {token_env!r}")
    if no_token and (token is not None or token_env is not None):
        _fail(EXIT_INVALID, "invalid_argument", "--no-token excludes --token and --token-env")
    client = _resolve_client(
        "mutate", url, uds, token, timeout, token_env=token_env, no_token=no_token
    )
    from ballastd.mcp.backends import RemoteBackend  # noqa: PLC0415
    from ballastd.mcp.server import McpServer  # noqa: PLC0415
    from ballastd.mcp.session import stdio_session  # noqa: PLC0415
    from ballastd.mcp.transports import create_mcp_app, run_stdio  # noqa: PLC0415

    backend = RemoteBackend(client, os.environ if transport == "stdio" else None)
    server = McpServer(backend)
    if transport == "stdio":
        with stdio_session(client) as session:
            backend.session = session
            server.on_eof = session.end
            asyncio.run(run_stdio(server))
        return

    from ballastd import winloop  # noqa: PLC0415
    from ballastd.api.auth import AuthConfig, ensure_bind_allowed  # noqa: PLC0415

    try:
        auth = AuthConfig.from_env(os.environ, read_var=read_token_env, mutate_var=mutate_token_env)
        ensure_bind_allowed(host, auth)
    except ConfigError as exc:
        _fail(EXIT_INVALID, exc.code, str(exc))
    click.echo(f"ballast mcp listening on http://{host}:{port}/mcp -> {client.target}", err=True)
    winloop.run_app(
        create_mcp_app(server, auth),
        host=host,
        port=port,
        log_level="info" if port == 0 else "warning",
        access_log=False,
        server_header=False,
    )


@mcp.command("config")
@click.option(
    "--client",
    "mcp_client",
    type=click.Choice(["claude-code", "codex", "cursor", "generic"]),
    default="generic",
    show_default=True,
    help="MCP client to configure.",
)
@click.option(
    "--transport",
    type=click.Choice(["stdio", "streamable-http"]),
    default="stdio",
    show_default=True,
    help="stdio: spawn `ballast mcp`; streamable-http: connect to the daemon's /mcp.",
)
@click.option(
    "--url",
    envvar="BALLAST_URL",
    default=None,
    help="Daemon base URL (env BALLAST_URL). Without one the entry is for the daemon of this "
    "machine: `ballast mcp` finds its address and token file. A URL never gets that token.",
)
@click.option("--name", default="ballastd", show_default=True, help="Server name in the client.")
@click.option(
    "--token-env",
    default="BALLASTD_TOKEN",
    show_default=True,
    help="Env var the client reads the bearer token from (never written into the snippet).",
)
@click.option("--no-token", is_flag=True, help="Omit auth (loopback daemon without tokens).")
@click.option(
    "--executable",
    type=click.Path(path_type=Path),
    default=None,
    help="ballast executable for stdio (default: this installation's, else `ballast`).",
)
@json_option
def mcp_config(
    mcp_client: str,
    transport: str,
    url: str | None,
    name: str,
    token_env: str,
    no_token: bool,
    executable: Path | None,
    as_json: bool,
) -> None:
    """Print an MCP client config snippet for ballastd (writes nothing)."""
    from ballastd.mcp.clientconfig import render_snippet  # noqa: PLC0415
    from ballastd.service import ServiceError, resolve_executable  # noqa: PLC0415

    try:
        exe = str(resolve_executable(executable))
    except ServiceError:
        exe = "ballast"
    try:
        snippet = render_snippet(
            mcp_client,  # type: ignore[arg-type]  # constrained by click.Choice
            transport,  # type: ignore[arg-type]
            executable=exe,
            url=url,
            local_url=local_url(
                warn=lambda text: click.echo(f"ballast: warning: {text}", err=True)
            ),
            name=name,
            token_env=None if no_token else token_env,
        )
    except ValueError as exc:
        _fail(EXIT_INVALID, "invalid_argument", str(exc), as_json=as_json)
    if as_json:
        _emit(True, snippet.to_json(), str)
        return
    click.echo(snippet.content, nl=False)
    click.echo(f"# add to: {snippet.where}", err=True)


# -- tray ------------------------------------------------------------------------------


@main.group(invoke_without_command=True)
@_connection_options
@click.option(
    "--interval",
    type=click.FloatRange(min=1.0, max=3600.0),
    default=5.0,
    show_default=True,
    help="Seconds between two looks at the daemon.",
)
@click.option("--from-menu", is_flag=True, hidden=True, help="Nobody reads the terminal.")
@click.pass_context
def tray(
    ctx: click.Context,
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    interval: float,
    from_menu: bool,
) -> None:
    """Show the daemon's health, workloads and leases in the tray or menu bar.

    Needs the optional extra `ballastd[tray]`. Stop, evict and drain ask first. --timeout
    limits these actions; reading the state is limited to 10 seconds.
    """
    if ctx.invoked_subcommand is not None:
        given = [name.replace("_", "-") for name in ctx.params if _is_given(ctx, name)]
        if given:
            _fail(
                EXIT_INVALID,
                "invalid_argument",
                f"--{given[0]} is not remembered by `ballast tray {ctx.invoked_subcommand}`; "
                "set BALLAST_URL or the default configuration instead",
            )
        return
    from ballastd.clientconf import user_config_dir  # noqa: PLC0415
    from ballastd.tray.alert import alert  # noqa: PLC0415
    from ballastd.tray.app import TrayApp  # noqa: PLC0415
    from ballastd.tray.desktop import DesktopUnavailable, open_desktop  # noqa: PLC0415
    from ballastd.tray.session import connect  # noqa: PLC0415
    from ballastd.tray.setup import find_here  # noqa: PLC0415
    from ballastd.tray.single import AlreadyRunning, only_one  # noqa: PLC0415

    unseen = from_menu or sys.stderr is None

    def refuse(code: str, message: str, shown: str | None = None) -> NoReturn:
        if unseen:
            alert(shown or message)
        _fail(EXIT_INVALID, code, message)

    warned: set[str] = set()

    def warn_once(message: str) -> None:
        if message not in warned:
            warned.add(message)
            _warn(message)

    dial = partial(connect, url=url, uds=uds, token=token, timeout=timeout, warn=warn_once)
    try:
        dial()
        desktop = open_desktop(warn_once)
    except ValueError as exc:
        refuse("invalid_argument", str(exc), _UNUSABLE)
    except DesktopUnavailable as exc:
        refuse("tray_unavailable", str(exc))
    named = url is not None or uds is not None
    directory = user_config_dir()
    here = (lambda: None) if named else (lambda: find_here(directory, os.environ))
    watched = uds or url or os.environ.get("BALLAST_UDS") or os.environ.get("BALLAST_URL") or ""
    try:
        with only_one(directory, watched):
            TrayApp(desktop, dial, find_local=here, interval_s=interval).run()
    except AlreadyRunning:
        message = "ballastd is running already: look for its icon next to the clock"
        if unseen:
            alert(message)
        click.echo(message)


def _is_given(ctx: click.Context, name: str) -> bool:
    return ctx.get_parameter_source(name) is click.core.ParameterSource.COMMANDLINE


@tray.group("autostart")
def tray_autostart() -> None:
    """Start the tray at login, for this user only."""


def _require_tray_extra(as_json: bool) -> None:
    from ballastd.tray.autostart import missing_modules  # noqa: PLC0415
    from ballastd.tray.desktop import DesktopUnavailable, require_backend  # noqa: PLC0415

    if missing := missing_modules():
        _fail(
            EXIT_INVALID,
            "tray_unavailable",
            f"the tray would not start, {' and '.join(missing)} missing: install `ballastd[tray]`",
            as_json=as_json,
        )
    try:
        require_backend()
    except DesktopUnavailable as exc:
        _fail(EXIT_INVALID, "tray_unavailable", str(exc), as_json=as_json)


def _autostart_result(as_json: bool, change: Callable[[Any], None]) -> None:
    from ballastd.tray.autostart import autostart  # noqa: PLC0415

    _entry_result(
        as_json, change, autostart, ("start at login", "enabled", "disabled"), "autostart enable"
    )


def _entry_result(
    as_json: bool,
    change: Callable[[Any], None],
    find: Callable[[], Any],
    words: tuple[str, str, str],
    again: str,
) -> None:
    from ballastd.service import ServiceError  # noqa: PLC0415

    what, on, off = words
    try:
        entry = find()
        change(entry)
        enabled = entry.is_enabled()
        program = entry.program() if enabled else None
        works = program is not None and Path(program).is_file()
        ours = entry.is_ours()
        data = {
            "enabled": enabled,
            "location": entry.location,
            "program_found": works if enabled else None,
        }
    except (OSError, ServiceError) as exc:
        _fail(EXIT_INVALID, f"{again.partition(' ')[0]}_failed", str(exc), as_json=as_json)
    state = on if data["enabled"] else off
    _emit(as_json, data, lambda: f"{what}: {state} ({data['location']})")
    if enabled and not ours:
        _warn(f"{data['location']} was not made by ballast")
    elif enabled and not works:
        _warn(
            f"the entry starts {program or 'a program that cannot be read from it'}, which is "
            f"not there: run `ballast tray {again}` again"
        )


@tray_autostart.command("enable")
@json_option
def tray_autostart_enable(as_json: bool) -> None:
    """Start the tray at every login. Enabling it again updates the path."""
    from ballastd.tray.autostart import login_command  # noqa: PLC0415

    _require_tray_extra(as_json)
    _autostart_result(as_json, lambda entry: entry.enable(login_command()))


@tray_autostart.command("disable")
@json_option
def tray_autostart_disable(as_json: bool) -> None:
    """Do not start the tray at login."""
    _autostart_result(as_json, lambda entry: entry.disable())


@tray_autostart.command("status")
@json_option
def tray_autostart_status(as_json: bool) -> None:
    """Say whether the tray starts at login."""
    _autostart_result(as_json, lambda _: None)


@tray.group("shortcut")
def tray_shortcut() -> None:
    """Put ballastd into the menu of programs, for this user only.

    Start menu on Windows, ~/Applications on macOS, the application menu on Linux.
    """


def _shortcut_result(as_json: bool, change: Callable[[Any], None]) -> None:
    from ballastd.tray.shortcut import shortcut  # noqa: PLC0415

    words = ("in the menu of programs", "yes", "no")
    _entry_result(as_json, change, shortcut, words, "shortcut install")


@tray_shortcut.command("install")
@json_option
def tray_shortcut_install(as_json: bool) -> None:
    """Add the shortcut. Installing it again updates the path."""
    from ballastd.tray.shortcut import menu_command  # noqa: PLC0415

    _require_tray_extra(as_json)
    _shortcut_result(as_json, lambda entry: entry.enable(menu_command()))


@tray_shortcut.command("remove")
@json_option
def tray_shortcut_remove(as_json: bool) -> None:
    """Remove the shortcut and its icon."""
    _shortcut_result(as_json, lambda entry: entry.disable())


@tray_shortcut.command("status")
@json_option
def tray_shortcut_status(as_json: bool) -> None:
    """Say whether the shortcut is there. Warns if what it starts is not."""
    _shortcut_result(as_json, lambda _: None)


# -- service ---------------------------------------------------------------------------


_SCOPE = click.option(
    "--scope",
    type=click.Choice(["user", "system"]),
    default="user",
    show_default=True,
    help="user: per-user service (no root); system: system-wide (root).",
)
_PLATFORM = click.option(
    "--platform",
    "platform_name",
    type=click.Choice(["auto", "systemd", "launchd", "taskscheduler"]),
    default="auto",
    show_default=True,
    help="Service manager (auto: systemd, launchd or, on Windows, taskscheduler).",
)


def _service_fail(exc: Exception, as_json: bool) -> NoReturn:
    from ballastd.service import ServiceError  # noqa: PLC0415

    if isinstance(exc, PlatformUnsupportedError):
        _unsupported(exc, as_json=as_json)
    invalid = isinstance(exc, ServiceError) and exc.invalid
    code = "invalid_argument" if invalid else "service_failed"
    _fail(EXIT_INVALID if invalid else EXIT_FAILED, code, str(exc), as_json=as_json)


def _human_service(data: dict[str, Any]) -> str:
    dry = data["dry_run"]
    if data["action"] == "install":
        verb = "would write" if dry else "wrote" if data["written"] else "unit"
    elif data["action"] == "uninstall":
        verb = "would remove" if dry and data["commands"] else "removed"
        if not data["removed"] and not (dry and data["commands"]):
            verb = "nothing to remove at"
    else:
        verb = "unit"
    lines = [f"{data['platform']} ({data['scope']}): {verb} {data['path']}"]
    prefix = "would run" if data["dry_run"] else "ran"
    lines += [f"  {prefix}: {' '.join(cmd)}" for cmd in data["commands"]]
    lines += [f"  {k}: {v}" for k, v in sorted(data.get("state", {}).items())]
    lines += [f"note: {n}" for n in data["notes"]]
    return "\n".join(lines)


def _is_missing(path: Path) -> bool:
    """Is there certainly no such file? Any failure to find out means that there may be."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _service_spec(
    platform_name: str,
    scope: str,
    config_path: Path | None,
    host: str | None,
    port: int | None,
    executable: Path | None,
    env_file: str | None,
    *,
    enable: bool = True,
) -> tuple[Any, Any]:
    """What to install, and where.

    A token file named with ``--env-file`` is required. Without that option an installed
    service keeps its own, required or not. Otherwise it is the default one, which is
    optional, but as launchd cannot be given one that may be missing, only if it is there.
    It is never left out silently, or the daemon would run without tokens after the next
    ``service install``. That includes one that cannot be looked for.
    """
    from ballastd.service import (  # noqa: PLC0415
        ServiceError,
        ServiceSpec,
        TokenFile,
        has_dot_components,
        installed_env_file,
        resolve_executable,
        resolve_windowless_python,
        service_paths,
    )
    from ballastd.service import resolve_platform as pick  # noqa: PLC0415

    platform = pick(platform_name)
    paths = service_paths(platform, scope)  # type: ignore[arg-type]  # click.Choice
    config = (config_path or paths.config).expanduser().absolute()
    tokens: TokenFile | None = None
    if env_file is not None:
        if has_dot_components(env_file):  # lexical: never .resolve() (follows symlinks)
            raise ServiceError(
                f"--env-file must name a file without '.' or '..' components: {env_file}",
                invalid=True,
            )
        tokens = TokenFile(Path(env_file).expanduser().absolute(), required=True)
    elif (installed := installed_env_file(platform, paths.unit)) is not None:
        tokens = installed
    elif platform == "systemd" or not _is_missing(paths.env_file):
        tokens = TokenFile(paths.env_file, required=False)
    program = resolve_executable if platform != "taskscheduler" else resolve_windowless_python
    spec = ServiceSpec(
        platform=platform,
        scope=scope,  # type: ignore[arg-type]
        executable=program(executable),
        config=config,
        env_file=tokens.path if tokens else None,
        env_file_required=tokens is not None and tokens.required,
        log_dir=paths.log_dir,
        host=host,
        port=port,
        enable=enable,
    )
    return spec, paths


def _align_with_config(spec: Any, api: Any) -> tuple[Any, list[str]]:
    """Keep the unit's --host/--port and the config's [api] from silently drifting apart.

    A flag equal to the config's value is dropped (the config stays the single
    source of truth); a differing one is kept, with a note that local ``ballast``
    clients (which read the config's [api]) will not find the daemon.
    """
    import dataclasses  # noqa: PLC0415

    notes: list[str] = []
    changes: dict[str, Any] = {}
    for field_name, configured in (("host", api.host), ("port", api.port)):
        flag = getattr(spec, field_name)
        if flag is None:
            continue
        if flag == configured:
            changes[field_name] = None
            continue
        notes.append(
            f"--{field_name} {flag} overrides {field_name} = {configured!r} in [api] of "
            f"{spec.config}: `ballast` clients read the config and will not find the daemon. "
            f"Set {field_name} = {flag!r} under [api] there instead (then omit --{field_name})"
        )
    return (dataclasses.replace(spec, **changes) if changes else spec), notes


def _service_options(func: _F) -> _F:
    for option in reversed(
        (
            _SCOPE,
            _PLATFORM,
            click.option(
                "--config",
                "config_path",
                type=click.Path(path_type=Path),
                envvar="BALLASTD_CONFIG",
                default=None,
                help="ballastd.toml for the service (default: ~/.config/ballastd/ballastd.toml, "
                "or /etc/ballastd/ballastd.toml for --scope system; env BALLASTD_CONFIG).",
            ),
            click.option("--host", default=None, help="Override the config's bind address."),
            click.option(
                "--port", type=click.IntRange(0, 65535), default=None, help="Override the port."
            ),
            click.option(
                "--executable",
                type=click.Path(path_type=Path),
                default=None,
                help="ballast executable to run (default: this installation's).",
            ),
            click.option(
                "--env-file",
                type=click.Path(),  # str: "." components survive for has_dot_components
                default=None,
                help="Bearer-token file (KEY=VALUE, mode 0600; default: the one of the installed "
                "service, else ballastd.env next to the default config, if it exists). "
                "systemd: EnvironmentFile=-. launchd: passed as `serve --env-file` and "
                "checked at install. Tokens are never "
                "written into the unit or plist.",
            ),
        )
    ):
        func = option(func)
    return func


@main.group()
def service() -> None:
    """Run the daemon as a service that comes back by itself.

    systemd on Linux, launchd on macOS, the Task Scheduler on Windows.
    """


@service.command("print")
@_service_options
def service_print(
    scope: str,
    platform_name: str,
    config_path: Path | None,
    host: str | None,
    port: int | None,
    executable: Path | None,
    env_file: str | None,
) -> None:
    """Print the unit file / plist that `install` would write (touches nothing)."""
    from ballastd.service import ServiceError, render  # noqa: PLC0415

    try:
        spec, _ = _service_spec(platform_name, scope, config_path, host, port, executable, env_file)
        if spec.config.is_file():
            spec, notes = _align_with_config(spec, _load_config_or_exit(spec.config).api)
            for note in notes:
                _warn(note)
        data = render(spec)
    except (ServiceError, PlatformUnsupportedError) as exc:
        _service_fail(exc, False)
    click.echo(data.decode("utf-16" if spec.platform == "taskscheduler" else "utf-8"), nl=False)


def _with_tokens(spec: Any, path: Path, *, dry_run: bool) -> tuple[Any, str]:
    """The service with a token file, which is made if there is none. No token is shown."""
    import dataclasses  # noqa: PLC0415

    from ballastd.envfile import (  # noqa: PLC0415
        TOKEN_ENV_DEFAULTS,
        EnvFileError,
        create_env_file,
        read_env_file,
    )

    if dry_run:
        found = not _is_missing(path)
        note = f"would keep the token file {path}" if found else f"would make {path}"
    elif create_env_file(path):
        note = f"made two tokens in {path}: keep that file private"
    elif not read_env_file(path, TOKEN_ENV_DEFAULTS):
        raise EnvFileError(f"{path} is there already but holds no token: delete it and try again")
    else:
        note = f"kept the token file that was there: {path}"
    return dataclasses.replace(spec, env_file=path, env_file_required=True), note


@service.command("install")
@_service_options
@click.option("--enable/--no-enable", default=True, show_default=True, help="Start at login/boot.")
@click.option("--start/--no-start", default=True, show_default=True, help="(Re)start it now.")
@click.option("--dry-run", is_flag=True, help="Show what would be written and run; change nothing.")
@click.option("--force", is_flag=True, help="Replace a unit file not generated by ballast.")
@click.option(
    "--create-tokens",
    is_flag=True,
    help="First make the token file with two random tokens, unless there is one. Never shown.",
)
@json_option
def service_install(
    scope: str,
    platform_name: str,
    config_path: Path | None,
    host: str | None,
    port: int | None,
    executable: Path | None,
    env_file: str | None,
    enable: bool,
    start: bool,
    dry_run: bool,
    force: bool,
    create_tokens: bool,
    as_json: bool,
) -> None:
    """Install (or update) and start the ballastd service.

    The config must exist and validate (unless --dry-run). With systemd the unit
    sets Delegate=yes so `cgroup_parent = "auto"` works without root.
    """
    import getpass  # noqa: PLC0415

    from ballastd import service as svc  # noqa: PLC0415

    try:
        spec, paths = _service_spec(
            platform_name, scope, config_path, host, port, executable, env_file, enable=enable
        )
        if not dry_run:  # wrong host or privileges beat a missing config
            svc.preflight(spec.platform, spec.scope, paths.unit, force=force)
    except (svc.ServiceError, PlatformUnsupportedError) as exc:
        _service_fail(exc, as_json)
    notes: list[str] = []
    bind_host = spec.host
    if spec.config.is_file():
        api = _load_config_or_exit(spec.config, as_json=as_json).api
        bind_host = spec.host or api.host
        spec, notes = _align_with_config(spec, api)
        for note in notes:
            _warn(note)
    elif dry_run:
        notes.append(f"{spec.config} does not exist yet: ballast init --detect -o {spec.config}")
    else:
        _fail(
            EXIT_INVALID,
            "config_missing",
            f"{spec.config} does not exist; create it with: ballast init --detect -o {spec.config}",
            as_json=as_json,
        )
    if create_tokens:
        try:
            spec, note = _with_tokens(spec, spec.env_file or paths.env_file, dry_run=dry_run)
        except (BallastError, OSError) as exc:
            _service_fail(exc, as_json)
        notes.append(note)
    try:
        user_name: str | None = getpass.getuser()
    except (KeyError, OSError):
        user_name = None
    try:
        report = svc.install(
            spec,
            paths.unit,
            start=start,
            dry_run=dry_run,
            force=force,
            runner=svc.run_command,
            user_name=user_name,
            bind_host=bind_host,
        )
    except (svc.ServiceError, PlatformUnsupportedError, OSError) as exc:
        _service_fail(exc, as_json)
    report.notes[:0] = notes
    _emit(as_json, report.to_json(), lambda: _human_service(report.to_json()))


def _drain_before_uninstall(
    drain: Callable[[], DrainResponse], *, force: bool, as_json: bool
) -> tuple[dict[str, Any] | None, list[str]]:
    """``POST /drain`` (closing the daemon to new work); fail closed unless ``force``."""
    keep = "the service was left installed; fix it, or pass --force to uninstall anyway"
    try:
        report = drain()
    except DaemonUnreachable as exc:
        if not force:
            _fail(EXIT_UNREACHABLE, "drain_failed", f"{exc}; {keep}", as_json=as_json)
        return None, [f"drain skipped, daemon unreachable ({exc}); uninstalled anyway (--force)"]
    except ApiError as exc:
        if not force:
            _fail(_api_exit(exc), exc.code, f"drain failed: {exc.message}; {keep}", as_json=as_json)
        return None, [f"drain failed ({exc.code}: {exc.message}); uninstalled anyway (--force)"]
    except ConfigError as exc:
        if not force:
            _fail(EXIT_FAILED, "drain_failed", f"{exc}; {keep}", as_json=as_json)
        return None, [f"drain failed ({exc}); uninstalled anyway (--force)"]
    data = report.model_dump(mode="json")
    if report.errors or not report.ok:
        if not force:
            if not as_json:
                click.echo(_human_drain(data), err=True)
            _fail(
                EXIT_FAILED,
                "drain_failed",
                f"{len(report.errors)} item(s) could not be released; {keep}",
                as_json=as_json,
                details={"drain": data},
            )
        return data, ["drain left items unreleased (see drain.errors); uninstalled anyway"]
    released, reserved = len(report.released_leases), len(report.released_reservations)
    return data, [f"drained first: {released} lease(s) and {reserved} reservation(s) released"]


@service.command("uninstall")
@_SCOPE
@_PLATFORM
@click.option("--dry-run", is_flag=True, help="Show what would be removed and run.")
@click.option(
    "--drain",
    "drain_first",
    is_flag=True,
    help="First release all reservations and stop all leased workloads via the running "
    "daemon (POST /drain, verified release), then remove the service. Without it, "
    "workloads keep running (KillMode=process / AbandonProcessGroup).",
)
@click.option("--force", is_flag=True, help="With --drain: uninstall even if the drain fails.")
@_connection_options
@json_option
def service_uninstall(
    scope: str,
    platform_name: str,
    dry_run: bool,
    drain_first: bool,
    force: bool,
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    as_json: bool,
) -> None:
    """Stop, disable and remove the ballastd service (optionally draining it first).

    --url/--uds/--token only matter with --drain. By default that asks the daemon the
    installed service runs, at the address and with the token file it was installed with.
    BALLAST_URL and BALLAST_UDS, and the tokens next to them, can be for another one and
    are ignored.
    """
    from ballastd import service as svc  # noqa: PLC0415

    drained: dict[str, Any] | None = None
    notes: list[str] = []
    try:
        platform = svc.resolve_platform(platform_name)
        path = svc.service_paths(platform, scope).unit  # type: ignore[arg-type]
        if drain_first and dry_run:
            notes.append("would drain the daemon first (POST /drain) and stop on failure")
        elif drain_first and not (path.exists() or path.is_symlink()):
            notes.append("not installed: nothing to drain")
        elif drain_first and platform == "taskscheduler":
            raise svc.ServiceError(
                "on Windows run `ballast drain --close` first, then uninstall without --drain",
                invalid=True,
            )
        elif drain_first:
            svc.uninstall_preflight(platform, scope, path)  # type: ignore[arg-type]
            pid: int | None = None
            try:
                if url is None and uds is None:
                    conn, pid = svc.installed_connection(
                        platform,
                        cast("svc.Scope", scope),
                        path,
                        token=token,
                        runner=svc.run_command,
                        warn=_warn,
                    )
                else:
                    environ = without_other_daemon(os.environ, _warn)
                    conn = resolve_connection(
                        "mutate", url=url, uds=uds, token=token, environ=environ, warn=_warn
                    )
            except (svc.ServiceError, ConfigError) as exc:
                if not force:
                    advice = "start it, name the daemon with --url or --uds, or pass --force"
                    _fail(EXIT_FAILED, "drain_failed", f"{exc}; {advice}", as_json=as_json)
                notes.append(f"drain skipped ({exc}); uninstalled anyway (--force)")
            else:
                client = _make_client(conn.url, conn.uds, conn.token, timeout, as_json=as_json)
                drain = partial(svc.drain_daemon, client, pid)
                drained, notes = _drain_before_uninstall(drain, force=force, as_json=as_json)
        report = svc.uninstall(
            platform,
            scope,  # type: ignore[arg-type]
            path,
            dry_run=dry_run,
            runner=svc.run_command,
            drained=drained is not None and drained["ok"],
        )
    except (svc.ServiceError, PlatformUnsupportedError, OSError) as exc:
        _service_fail(exc, as_json)
    report.notes[:0] = notes
    data = report.to_json()
    if drained is not None:
        data["drain"] = drained
    _emit(as_json, data, lambda: _human_service(data))


@service.command("status")
@_SCOPE
@_PLATFORM
@json_option
def service_status(scope: str, platform_name: str, as_json: bool) -> None:
    """Is the service installed and running? Exits 1 if not running."""
    from ballastd import service as svc  # noqa: PLC0415

    try:
        platform = svc.resolve_platform(platform_name)
        path = svc.service_paths(platform, scope).unit  # type: ignore[arg-type]
        report = svc.status(platform, scope, path, runner=svc.run_command)  # type: ignore[arg-type]
    except (svc.ServiceError, PlatformUnsupportedError) as exc:
        _service_fail(exc, as_json)
    _emit(as_json, report.to_json(), lambda: _human_service(report.to_json()))
    if not report.state.get("running"):
        raise SystemExit(EXIT_FAILED)


def _switch_service(change: str, scope: str, platform_name: str, as_json: bool) -> None:
    from ballastd import service as svc  # noqa: PLC0415

    try:
        platform = svc.resolve_platform(platform_name)
        path = svc.service_paths(platform, scope).unit  # type: ignore[arg-type]
        report = getattr(svc, change)(platform, scope, path, runner=svc.run_command)
    except (svc.ServiceError, PlatformUnsupportedError, OSError) as exc:
        _service_fail(exc, as_json)
    _emit(as_json, report.to_json(), lambda: _human_service(report.to_json()))


@service.command("start")
@_SCOPE
@_PLATFORM
@json_option
def service_start(scope: str, platform_name: str, as_json: bool) -> None:
    """Start the installed service."""
    _switch_service("start", scope, platform_name, as_json)


@service.command("stop")
@_SCOPE
@_PLATFORM
@json_option
def service_stop(scope: str, platform_name: str, as_json: bool) -> None:
    """Stop the installed service. `service start` brings it back.

    Workloads keep running, except on Windows, where they end with the daemon.
    """
    _switch_service("stop", scope, platform_name, as_json)


@main.command(hidden=True)
@click.option("--config", "config_path", type=click.Path(path_type=Path), required=True)
@click.option("--log-dir", type=click.Path(path_type=Path), required=True)
@click.option("--env-file", type=click.Path(path_type=Path), default=None)
def supervise(config_path: Path, log_dir: Path, env_file: Path | None) -> None:
    """Run `ballast serve` and start it again whenever it ends (for `ballast service`)."""
    from ballastd.supervisor import serve_command  # noqa: PLC0415
    from ballastd.supervisor import supervise as keep_running  # noqa: PLC0415

    keep_running(serve_command(config_path, env_file), log_dir)


# -- offline checks --------------------------------------------------------------------


@main.group()
def config() -> None:
    """Configuration commands."""


@config.command("check")
@click.argument("path", type=click.Path(path_type=Path))
@json_option
def config_check(path: Path, as_json: bool) -> None:
    """Strictly validate a ballastd TOML config file."""
    cfg = _load_config_or_exit(path, as_json=as_json)
    kind = "unified" if cfg.topology.is_unified else "split"
    data = {
        "ok": True,
        "pools": len(cfg.topology.pools),
        "topology": kind,
        "domains": len(cfg.topology.domains),
        "workloads": len(cfg.workloads),
        "driver": cfg.daemon.driver,
    }
    _emit(
        as_json,
        data,
        lambda: (
            f"ok: {len(cfg.topology.pools)} pool(s) ({kind}), "
            f"{len(cfg.topology.domains)} domain(s), {len(cfg.workloads)} workload(s)"
        ),
    )


@main.group()
def state() -> None:
    """State store commands."""


@state.command("breaches")
@click.argument("path", type=click.Path(path_type=Path))
@click.option(
    "--acknowledge",
    metavar="WORKLOAD_ID",
    help="Nothing of this workload runs any more: let the next start release its memory.",
)
@json_option
def state_breaches(path: Path, acknowledge: str | None, as_json: bool) -> None:
    """Workloads that a process escaped from on Windows, whose memory therefore stays held.

    End what is left of the workload yourself and stop ballastd before you use --acknowledge,
    then start it again. After a restart of Windows ballastd releases by itself what it can
    prove to be from before it; acknowledge the rest.
    """
    _require_daemon_host("reading a local state store", as_json=as_json)
    try:
        if acknowledge is None:
            with _open_state(path) as store:
                found = store.list_breaches()
        else:
            lock = importlib.import_module("ballastd.store.lock").StateDirLock
            with lock.acquire(path.parent), _open_state(path, read_only=False) as store:
                found = (store.acknowledge_breach(acknowledge),)
    except StateStoreError as exc:
        _fail(EXIT_INVALID, exc.code, str(exc), as_json=as_json)
    what = "acknowledged" if acknowledge is not None else "breached"
    _emit(
        as_json,
        {"ok": True, what: [each.model_dump(mode="json") for each in found]},
        lambda: "\n".join(f"{what}: {b.workload_id} ({b.scope})" for b in found) or "no breaches",
    )


@state.command("check")
@click.argument("path", type=click.Path(path_type=Path))
@json_option
def state_check(path: Path, as_json: bool) -> None:
    """Fully validate a state store without modifying it (fails closed)."""
    _require_daemon_host("reading a local state store", as_json=as_json)
    try:
        with _open_state(path) as store:
            data = {
                "ok": True,
                "schema_version": store.schema_version,
                "journal_mode": store.journal_mode,
                "workloads": len(store.list_workloads()),
                "leases": len(store.list_leases()),
            }
    except StateStoreError as exc:
        _fail(EXIT_INVALID, exc.code, str(exc), as_json=as_json)
    _emit(
        as_json,
        data,
        lambda: (
            f"ok: schema version {data['schema_version']}, journal {data['journal_mode']}, "
            f"{data['workloads']} workload(s), {data['leases']} lease(s)"
        ),
    )
