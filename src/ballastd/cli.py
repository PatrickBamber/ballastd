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
7     ``run``: the lease was lost while the command was running
127   ``run``: the command could not be executed
====  ==========================================================================

With ``--json``, results go to stdout as JSON and so does every failure, as
``{"error": {"code", "message"}}`` (``run`` with a COMMAND refuses ``--json``:
stdout belongs to COMMAND). Diagnostics always go to stderr.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from functools import wraps
from pathlib import Path
from typing import Any, NoReturn, TypeVar

import click
from pydantic import ValidationError

from ballastd import __version__, hostos
from ballastd.client import (
    DEFAULT_URL,
    ApiError,
    BallastClient,
    DaemonUnreachable,
    quote_segment,
)
from ballastd.config import DaemonConfig, DriverKind, load_config
from ballastd.delegation import resolve_config_cgroups
from ballastd.errors import BallastError, ConfigError, PlatformUnsupportedError, StateStoreError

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


# -- output helpers --------------------------------------------------------------------


def _fail(exit_code: int, code: str, message: str, *, as_json: bool = False) -> NoReturn:
    """Exit with ``exit_code``: ``code: message`` on stderr, and the error envelope on
    stdout when ``as_json``."""
    if as_json:
        click.echo(json.dumps({"error": {"code": code, "message": message}}, sort_keys=True))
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
        _fail(_api_exit(exc), exc.code, exc.message, as_json=as_json)
    except ValueError as exc:  # e.g. a NaN in the request body
        _fail(EXIT_INVALID, "invalid_argument", str(exc), as_json=as_json)


def json_option(func: _F) -> _F:
    return click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output.")(
        func
    )


def client_options(func: _F) -> _F:
    @click.option(
        "--url",
        envvar="BALLAST_URL",
        default=DEFAULT_URL,
        show_default=True,
        help="Daemon base URL (env BALLAST_URL).",
    )
    @click.option(
        "--uds",
        envvar="BALLAST_UDS",
        default=None,
        help="Talk to the daemon over this Unix socket instead (env BALLAST_UDS).",
    )
    @click.option(
        "--token",
        envvar=["BALLAST_TOKEN", "BALLASTD_TOKEN"],
        default=None,
        help="Bearer token (env BALLAST_TOKEN or BALLASTD_TOKEN; prefer env over the flag).",
    )
    @click.option("--timeout", type=float, default=600.0, show_default=True, help="Seconds.")
    @wraps(func)
    def wrapper(url: str, uds: str | None, token: str | None, timeout: float, **kwargs: Any) -> Any:
        client = _make_client(url, uds, token, timeout, as_json=kwargs.get("as_json", False))
        return func(client=client, **kwargs)

    return wrapper  # type: ignore[return-value]


def _make_client(
    url: str, uds: str | None, token: str | None, timeout: float, *, as_json: bool = False
) -> BallastClient:
    try:
        return BallastClient(url, uds=uds, token=token or None, timeout=timeout)
    except ValueError as exc:
        _fail(EXIT_INVALID, "invalid_argument", str(exc), as_json=as_json)


def _unsupported(exc: PlatformUnsupportedError, *, as_json: bool = False) -> NoReturn:
    _fail(EXIT_INVALID, exc.code, str(exc), as_json=as_json)


def _require_posix(feature: str, *, as_json: bool = False) -> None:
    try:
        hostos.require_posix(feature)
    except PlatformUnsupportedError as exc:
        _unsupported(exc, as_json=as_json)


def _load_config_or_exit(path: Path, *, as_json: bool = False) -> DaemonConfig:
    try:
        return load_config(path)
    except ConfigError as exc:
        _fail(EXIT_INVALID, exc.code, str(exc), as_json=as_json)
    except ValidationError as exc:
        _fail(EXIT_INVALID, "invalid_configuration", str(exc), as_json=as_json)


# -- root ------------------------------------------------------------------------------


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="ballast")
def main() -> None:
    """Coordinate memory-heavy local AI workloads."""


# -- serve -----------------------------------------------------------------------------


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
    help="Read the token variables from this KEY=VALUE file (POSIX; must be a regular "
    "file owned by this user, mode 0600, not a symlink). Only the --read-token-env / "
    "--mutate-token-env names are allowed; a variable set both here and in the "
    "environment is an error (no precedence). Values are never exported to workloads.",
)
@click.option(
    "--log-level",
    type=click.Choice(["debug", "info", "warning", "error"]),
    default="warning",
    show_default=True,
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
) -> None:
    """Run the ballastd daemon (HTTP API + /mcp)."""
    _require_posix("running the ballastd daemon (`ballast serve`)")
    from ballastd.api.auth import AuthConfig, ensure_bind_allowed  # noqa: PLC0415 - light CLI
    from ballastd.api.runtime import ServerSettings  # noqa: PLC0415
    from ballastd.api.server import create_app  # noqa: PLC0415
    from ballastd.api.server import serve as run_server  # noqa: PLC0415

    if demo and fake:
        _fail(EXIT_INVALID, "invalid_argument", "--demo and --fake are mutually exclusive")
    cfg = _load_config_or_exit(config_path)
    driver: DriverKind = "demo" if demo else "fake" if fake else cfg.daemon.driver
    if driver in ("process", "demo"):
        try:
            hostos.require_linux(f"the {driver!r} driver (`ballast serve`)")
        except PlatformUnsupportedError as exc:
            _unsupported(exc)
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
    logging.basicConfig(
        level=log_level.upper(), stream=sys.stderr, format="%(asctime)s %(name)s %(message)s"
    )
    try:
        settings = ServerSettings(
            config=cfg,
            driver=driver,
            auth=auth,
            host=host or cfg.api.host,
            port=cfg.api.port if port is None else port,
            uds=socket_path,
            tcp=not no_tcp,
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
        scopes = f", cgroup_parent={cfg.daemon.cgroup_parent}" if driver == "process" else ""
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


# -- status / plan ---------------------------------------------------------------------


def _human_status(data: dict[str, Any]) -> str:
    lines = [f"ballastd {data['version']} driver={data['driver']} generation={data['generation']}"]
    lines.append("pools:")
    for p in data["pools"]:
        lines.append(
            f"  {p['pool']:<14} {p['kind']:<8} available={_gib(p['observed_available_bytes'])} "
            f"floor={_gib(p['floor_bytes'])} debt={_gib(p['debt_bytes'])} "
            f"headroom={_gib(p['headroom_bytes'])}"
        )
    lines.append(f"workloads: {len(data['workloads'])}")
    for w in data["workloads"]:
        charges = ", ".join(f"{d}={_gib(b)}" for d, b in sorted(w["charges"].items()))
        lines.append(f"  {w['workload_id']:<30} {w['state']:<9} owner={w['owner']} {charges}")
    lines.append(f"leases: {len(data['leases'])}")
    for lease in data["leases"]:
        exp = lease.get("expires_in_s")
        until = "never" if exp is None else f"{exp:.0f}s"
        lines.append(
            f"  {lease['lease_id']:<24} {lease['workload_id']:<30} owner={lease['owner']} "
            f"expires_in={until}"
        )
    psi = data["psi"]
    if psi["enabled"]:
        lines.append(
            f"psi: some.avg10={psi['some_avg10']} full.avg10={psi['full_avg10']} "
            f"thrashing={psi['thrashing']}"
        )
    else:
        lines.append("psi: guard disabled")
    if data.get("inconsistent"):
        lines.append(f"INCONSISTENT: {data['inconsistent']}")
    return "\n".join(lines)


def _local_status(path: Path, as_json: bool) -> None:
    from ballastd.store import StateStore  # noqa: PLC0415 - POSIX-only

    _require_posix("reading a local state store", as_json=as_json)
    try:
        with StateStore.open(path, read_only=True) as store:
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
@client_options
@click.option(
    "--state",
    "state_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Read this state store read-only instead of querying the daemon.",
)
@json_option
def status(client: BallastClient, state_path: Path | None, as_json: bool) -> None:
    """Show memory pools, headroom, workloads, leases and PSI state.

    Exits 1 if the daemon reports itself inconsistent or not ready.
    """
    if state_path is not None:
        _local_status(state_path, as_json)
        return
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
@client_options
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
        if data.get("thrashing"):
            lines.append(f"  thrash guard would refuse: {data.get('thrash_reason')}")
        return "\n".join(lines)

    _emit(as_json, data, human)
    if not data["feasible"] or data.get("thrashing"):
        raise SystemExit(EXIT_FAILED)


# -- run (lease wrapper) ---------------------------------------------------------------


class _Renewer(threading.Thread):
    def __init__(self, client: BallastClient, lease_id: str, owner: str, every_s: float) -> None:
        super().__init__(name="ballast-renew", daemon=True)
        self._client = client
        self._path = f"/leases/{quote_segment(lease_id)}/renew"
        self._owner = owner
        self._every = every_s
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._lost: str | None = None
        self.on_lost: Callable[[], None] = lambda: None

    @property
    def lost(self) -> str | None:
        with self._lock:
            return self._lost

    def finish(self) -> str | None:
        """Stop renewing; return why the lease was lost *before* that, if it was.

        Atomic with respect to the renew thread: a renewal still in flight that
        fails afterwards (e.g. 404 because we just released) is not a loss.
        """
        with self._lock:
            self._stop_event.set()
            return self._lost

    def run(self) -> None:
        while not self._stop_event.wait(self._every):
            try:
                self._client.call("POST", self._path, {"owner": self._owner})
            except ApiError as exc:
                if exc.status in (404, 409, 410):
                    with self._lock:
                        if self._stop_event.is_set():
                            return
                        self._lost = f"{exc.code}: {exc.message}"
                    self.on_lost()
                    return
                click.echo(f"ballast run: renew failed: {exc}", err=True)
            except DaemonUnreachable as exc:
                click.echo(f"ballast run: renew failed: {exc}", err=True)


@main.command(context_settings={"ignore_unknown_options": True})
@click.argument("workload")
@click.argument("command", nargs=-1, type=click.UNPROCESSED)
@click.option("--owner", default=None, help="Lease owner id (default: run-<pid>).")
@click.option("--ttl", "ttl_s", type=float, default=None, help="Hard lease TTL (seconds).")
@click.option("--idle-ttl", "idle_ttl_s", type=float, default=None, help="Idle TTL (seconds).")
@click.option(
    "--renew-every",
    type=click.FloatRange(min=0.05),
    default=None,
    help="Heartbeat period (default: idle TTL / 3, else 30s).",
)
@client_options
@json_option
def run(
    client: BallastClient,
    workload: str,
    command: tuple[str, ...],
    owner: str | None,
    ttl_s: float | None,
    idle_ttl_s: float | None,
    renew_every: float | None,
    as_json: bool,
) -> None:
    """Hold a lease on WORKLOAD while running COMMAND (argv, after --).

    Acquires the lease (the daemon starts the workload), runs COMMAND with
    BALLAST_LEASE_ID / BALLAST_WORKLOAD_ID set, renews the lease heartbeat and
    releases it when COMMAND exits or on SIGINT/SIGTERM. Without COMMAND the
    lease is held until SIGINT/SIGTERM. Exits with COMMAND's exit status.
    """
    if any(
        x is not None and (not math.isfinite(x) or x <= 0) for x in (ttl_s, idle_ttl_s, renew_every)
    ):
        _fail(
            EXIT_INVALID,
            "invalid_argument",
            "lease intervals must be positive and finite",
            as_json=as_json,
        )
    if as_json and command:
        _fail(
            EXIT_INVALID,
            "invalid_argument",
            "--json cannot be combined with COMMAND (stdout belongs to COMMAND)",
            as_json=True,
        )
    owner = owner or f"run-{os.getpid()}"
    body: dict[str, Any] = {"workload": workload, "owner": owner}
    if ttl_s is not None:
        body["ttl_s"] = ttl_s
    if idle_ttl_s is not None:
        body["idle_ttl_s"] = idle_ttl_s
    session = _LeaseSession(client, owner)
    raise SystemExit(session.run(body, command, renew_every=renew_every, as_json=as_json))


class _LeaseSession:
    """Runs (or holds) under a lease; always releases it unless it was lost.

    SIGINT/SIGTERM handlers are installed *before* the lease is requested, so a
    signal that arrives while acquiring still releases the lease once it exists.
    """

    def __init__(self, client: BallastClient, owner: str) -> None:
        self.client = client
        self.owner = owner
        self.workload_id = ""
        self.lease_id = ""
        self.renewer: _Renewer | None = None
        self.stop_holding = threading.Event()
        self.child: subprocess.Popen[bytes] | None = None
        self.received: list[int] = []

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
        click.echo(f"ballast run: lease lost: {lost}", err=True)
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
        if self.stop_holding.is_set() or (self.renewer and self.renewer.lost is not None):
            return self._interrupted() or EXIT_LEASE_LOST
        env = {
            **os.environ,
            "BALLAST_LEASE_ID": self.lease_id,
            "BALLAST_WORKLOAD_ID": self.workload_id,
        }
        try:
            self.child = subprocess.Popen(list(command), env=env)  # noqa: S603 - user argv
        except OSError as exc:
            click.echo(f"ballast run: cannot execute {command[0]!r}: {exc}", err=True)
            return EXIT_NOT_EXECUTABLE
        # A signal or renewal failure can land inside Popen, before child is assigned.
        if self.stop_holding.is_set():
            self._signal_child(self.received[0] if self.received else signal.SIGTERM)
        rc = self.child.wait()
        return 128 - rc if rc < 0 else rc

    def _release(self) -> bool:
        try:
            self.client.call(
                "DELETE", f"/leases/{quote_segment(self.lease_id)}", {"owner": self.owner}
            )
        except (ApiError, DaemonUnreachable) as exc:
            click.echo(f"ballast run: release failed: {exc}", err=True)
            return False
        click.echo(f"ballast run: released {self.lease_id}", err=True)
        return True

    def run(
        self,
        body: dict[str, Any],
        command: tuple[str, ...],
        *,
        renew_every: float | None,
        as_json: bool,
    ) -> int:
        previous = {s: signal.signal(s, self._forward) for s in (signal.SIGINT, signal.SIGTERM)}
        try:
            acquired = _client_errors(as_json, lambda: self.client.call("POST", "/leases", body))
            lease = acquired["lease"]
            self.workload_id = acquired["workload_id"]
            self.lease_id = lease["lease_id"]
            if as_json:
                click.echo(json.dumps(acquired, sort_keys=True))
            click.echo(f"ballast run: acquired {self.lease_id} for {self.workload_id}", err=True)
            every = renew_every or (lease.get("idle_ttl_s") or 90.0) / 3
            return self._hold(command, every)
        finally:
            for s, handler in previous.items():
                signal.signal(s, handler)

    def _hold(self, command: tuple[str, ...], every: float) -> int:
        renewer = self.renewer = _Renewer(self.client, self.lease_id, self.owner, every)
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
    default=None,
    help="Workload driver (default: 'process'; 'fake' on macOS, the only driver it can serve).",
)
@click.option("--state-dir", default="state", show_default=True)
@click.option("--proc-root", type=click.Path(path_type=Path), default=Path("/proc"), hidden=True)
@click.option("--sys-root", type=click.Path(path_type=Path), default=Path("/sys"), hidden=True)
def init(
    detect: bool,
    output: Path | None,
    force: bool,
    driver: str | None,
    state_dir: str,
    proc_root: Path,
    sys_root: Path,
) -> None:
    """Generate a starter ballastd.toml (validated before it is written)."""
    from ballastd.delegation import user_delegation_available  # noqa: PLC0415
    from ballastd.hostsetup import default_driver, detected_config, render_config  # noqa: PLC0415
    from ballastd.probes import HardwareDetector  # noqa: PLC0415
    from ballastd.topology import Topology  # noqa: PLC0415

    if output is not None and output.exists() and not force:
        _fail(EXIT_INVALID, "output_exists", f"refusing to overwrite {output} (use --force)")
    try:
        if detect:
            report = HardwareDetector(proc_root, sys_root).detect()
            driver = driver or default_driver(report.system)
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
                driver=driver or default_driver(sys.platform),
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
    with output.open(mode, encoding="utf-8") as fh:
        fh.write(text)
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
    "--cgroup", default=None, help="Also measure a workload cgroup's peak (e.g. /ballast/x)."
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
                f"  {cgroup}: peak {_gib(result.cgroup_peak_bytes)} -> recommended charge "
                f"{result.recommended_charge_bytes} ({_gib(result.recommended_charge_bytes)})"
            )
        return "\n".join(lines)

    _emit(as_json, result.to_json(), human)


# -- mcp -------------------------------------------------------------------------------


@main.group(invoke_without_command=True)
@click.option(
    "--transport",
    type=click.Choice(["stdio", "streamable-http"]),
    default="stdio",
    show_default=True,
)
@click.option(
    "--url",
    envvar="BALLAST_URL",
    default=DEFAULT_URL,
    show_default=True,
    help="Daemon base URL (env BALLAST_URL).",
)
@click.option(
    "--uds",
    envvar="BALLAST_UDS",
    default=None,
    help="Talk to the daemon over this Unix socket instead (env BALLAST_UDS).",
)
@click.option(
    "--token",
    envvar=["BALLAST_TOKEN", "BALLASTD_TOKEN"],
    default=None,
    help="Bearer token (env BALLAST_TOKEN or BALLASTD_TOKEN; prefer env over the flag).",
)
@click.option(
    "--token-env",
    default=None,
    help="Read the daemon bearer token from this env var instead (overrides --token).",
)
@click.option("--timeout", type=float, default=600.0, show_default=True, help="Seconds.")
@click.option(
    "--host", default="127.0.0.1", show_default=True, help="streamable-http bind address."
)
@click.option("--port", type=click.IntRange(0, 65535), default=7434, show_default=True)
@click.option("--read-token-env", default="BALLASTD_READ_TOKEN", show_default=True)
@click.option("--mutate-token-env", default="BALLASTD_MUTATE_TOKEN", show_default=True)
def mcp(
    transport: str,
    url: str,
    uds: str | None,
    token: str | None,
    token_env: str | None,
    timeout: float,
    host: str,
    port: int,
    read_token_env: str,
    mutate_token_env: str,
) -> None:
    """MCP server for agents; tools proxy to the running daemon.

    The daemon also serves MCP itself at /mcp (streamable HTTP). Run
    `ballast mcp config --client ...` for a client configuration snippet.
    """
    if click.get_current_context().invoked_subcommand is not None:
        return  # e.g. `mcp config`: needs no daemon client
    if token_env is not None:
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", token_env) is None:
            _fail(EXIT_INVALID, "invalid_argument", f"invalid --token-env {token_env!r}")
        token = os.environ.get(token_env) or None
    client = _make_client(url, uds, token, timeout)
    from ballastd.mcp.backends import RemoteBackend  # noqa: PLC0415
    from ballastd.mcp.server import McpServer  # noqa: PLC0415
    from ballastd.mcp.transports import create_mcp_app, run_stdio  # noqa: PLC0415

    server = McpServer(RemoteBackend(client))
    if transport == "stdio":
        asyncio.run(run_stdio(server))
        return

    import uvicorn  # noqa: PLC0415

    from ballastd.api.auth import AuthConfig, ensure_bind_allowed  # noqa: PLC0415

    try:
        auth = AuthConfig.from_env(os.environ, read_var=read_token_env, mutate_var=mutate_token_env)
        ensure_bind_allowed(host, auth)
    except ConfigError as exc:
        _fail(EXIT_INVALID, exc.code, str(exc))
    click.echo(f"ballast mcp listening on http://{host}:{port}/mcp -> {client.target}", err=True)
    uvicorn.run(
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
    default=DEFAULT_URL,
    show_default=True,
    help="Daemon base URL (env BALLAST_URL).",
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
    url: str,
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
    type=click.Choice(["auto", "systemd", "launchd"]),
    default="auto",
    show_default=True,
    help="Service manager (auto: systemd on Linux, launchd on macOS).",
)


def _require_service_host(as_json: bool = False) -> None:
    """`ballast service` manages systemd/launchd; say so plainly on Windows."""
    if hostos.is_windows():
        _fail(
            EXIT_INVALID,
            "platform_unsupported",
            f"`ballast service` manages {hostos.SERVICE_PLATFORMS} services; local service "
            "management is not supported on Windows. Run the daemon on a Linux host and use "
            "this one as a client: point ballast at it with --url (or BALLAST_URL)",
            as_json=as_json,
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
    from ballastd.service import (  # noqa: PLC0415
        ServiceError,
        ServiceSpec,
        has_dot_components,
        resolve_executable,
        service_paths,
    )
    from ballastd.service import resolve_platform as pick  # noqa: PLC0415

    platform = pick(platform_name)
    paths = service_paths(platform, scope)  # type: ignore[arg-type]  # click.Choice
    config = (config_path or paths.config).expanduser().absolute()
    env_path: Path | None = None
    if env_file is not None:
        if has_dot_components(env_file):  # lexical: never .resolve() (follows symlinks)
            raise ServiceError(
                f"--env-file must name a file without '.' or '..' components: {env_file}",
                invalid=True,
            )
        env_path = Path(env_file).expanduser().absolute()
    elif platform == "systemd":  # optional there (EnvironmentFile=-); launchd: opt-in only
        env_path = paths.env_file
    spec = ServiceSpec(
        platform=platform,
        scope=scope,  # type: ignore[arg-type]
        executable=resolve_executable(executable),
        config=config,
        env_file=env_path,
        log_dir=paths.log_dir,
        host=host,
        port=port,
        enable=enable,
    )
    return spec, paths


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
                help="Bearer-token file (KEY=VALUE, mode 0600). systemd: EnvironmentFile=- "
                "(optional; default next to the default config). launchd: passed as "
                "`serve --env-file` (no default; the file must exist and is checked at "
                "install). Tokens are never written into the unit or plist.",
            ),
        )
    ):
        func = option(func)
    return func


@main.group()
def service() -> None:
    """Run the daemon as a systemd (Linux) or launchd (macOS) service."""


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

    _require_service_host()
    try:
        spec, _ = _service_spec(platform_name, scope, config_path, host, port, executable, env_file)
        data = render(spec)
    except (ServiceError, PlatformUnsupportedError) as exc:
        _service_fail(exc, False)
    click.echo(data.decode("utf-8"), nl=False)


@service.command("install")
@_service_options
@click.option("--enable/--no-enable", default=True, show_default=True, help="Start at login/boot.")
@click.option("--start/--no-start", default=True, show_default=True, help="(Re)start it now.")
@click.option("--dry-run", is_flag=True, help="Show what would be written and run; change nothing.")
@click.option("--force", is_flag=True, help="Replace a unit file not generated by ballast.")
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
    as_json: bool,
) -> None:
    """Install (or update) and start the ballastd service.

    The config must exist and validate (unless --dry-run). With systemd the unit
    sets Delegate=yes so `cgroup_parent = "auto"` works without root.
    """
    import getpass  # noqa: PLC0415

    from ballastd import service as svc  # noqa: PLC0415

    _require_service_host(as_json)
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
        bind_host = spec.host or _load_config_or_exit(spec.config, as_json=as_json).api.host
    elif dry_run:
        notes.append(f"{spec.config} does not exist yet: ballast init --detect -o {spec.config}")
    else:
        _fail(
            EXIT_INVALID,
            "config_missing",
            f"{spec.config} does not exist; create it with: ballast init --detect -o {spec.config}",
            as_json=as_json,
        )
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


@service.command("uninstall")
@_SCOPE
@_PLATFORM
@click.option("--dry-run", is_flag=True, help="Show what would be removed and run.")
@json_option
def service_uninstall(scope: str, platform_name: str, dry_run: bool, as_json: bool) -> None:
    """Stop, disable and remove the ballastd service."""
    from ballastd import service as svc  # noqa: PLC0415

    _require_service_host(as_json)
    try:
        platform = svc.resolve_platform(platform_name)
        path = svc.service_paths(platform, scope).unit  # type: ignore[arg-type]
        report = svc.uninstall(
            platform,
            scope,  # type: ignore[arg-type]
            path,
            dry_run=dry_run,
            runner=svc.run_command,
        )
    except (svc.ServiceError, PlatformUnsupportedError, OSError) as exc:
        _service_fail(exc, as_json)
    _emit(as_json, report.to_json(), lambda: _human_service(report.to_json()))


@service.command("status")
@_SCOPE
@_PLATFORM
@json_option
def service_status(scope: str, platform_name: str, as_json: bool) -> None:
    """Is the service installed and running? Exits 1 if not running."""
    from ballastd import service as svc  # noqa: PLC0415

    _require_service_host(as_json)
    try:
        platform = svc.resolve_platform(platform_name)
        path = svc.service_paths(platform, scope).unit  # type: ignore[arg-type]
        report = svc.status(platform, scope, path, runner=svc.run_command)  # type: ignore[arg-type]
    except (svc.ServiceError, PlatformUnsupportedError) as exc:
        _service_fail(exc, as_json)
    _emit(as_json, report.to_json(), lambda: _human_service(report.to_json()))
    if not report.state.get("running"):
        raise SystemExit(EXIT_FAILED)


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


@state.command("check")
@click.argument("path", type=click.Path(path_type=Path))
@json_option
def state_check(path: Path, as_json: bool) -> None:
    """Fully validate a state store without modifying it (fails closed)."""
    from ballastd.store import StateStore  # noqa: PLC0415 - POSIX-only

    _require_posix("reading a local state store", as_json=as_json)
    try:
        with StateStore.open(path, read_only=True) as store:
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
