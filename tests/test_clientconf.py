"""Client endpoint/token resolution and the CLI commands built on it.

Daemons here are a tiny recording HTTP stub on loopback; files live under
``tmp_path`` and the service manager is a fake runner (nothing on the host is
touched). ``XDG_CONFIG_HOME`` is redirected per test.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ballastd import service as svc
from ballastd.cli import (
    EXIT_FAILED,
    EXIT_INVALID,
    EXIT_LEASE_LOST,
    EXIT_REFUSED,
    EXIT_UNREACHABLE,
    _align_with_config,
    default_renew_interval,
    main,
    parse_size,
)
from ballastd.clientconf import (
    DEFAULT_URL,
    client_host,
    resolve_connection,
    role_token_vars,
    user_config_dir,
)
from ballastd.config import ApiConfig
from ballastd.hostsetup import render_config
from ballastd.service import CommandResult, ServiceSpec, render_systemd_unit
from tests.helpers import UMA

posix_only = pytest.mark.skipif(os.name != "posix", reason="env files are POSIX-only")

TOKEN_R = "read-token-" + "r" * 20
TOKEN_M = "mutate-token-" + "m" * 20
SECRET = "file-secret-" + "s" * 20


def _write(path: Path, text: str, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


# -- resolution (pure) -----------------------------------------------------------------


class TestResolution:
    def test_defaults(self, tmp_path: Path) -> None:
        conn = resolve_connection("read", environ={}, config_dir=tmp_path)
        assert (conn.url, conn.uds, conn.token) == (DEFAULT_URL, None, None)
        assert conn.endpoint_source == "default"
        assert conn.token_source is None

    def test_endpoint_priority(self, tmp_path: Path) -> None:
        _write(tmp_path / "ballastd.toml", '[api]\nhost = "127.0.0.2"\nport = 9001\n')
        env = {"BALLAST_URL": "http://127.0.0.3:9002", "BALLAST_UDS": "/run/env.sock"}

        def endpoint(**kw: Any) -> tuple[str, str | None, str]:
            c = resolve_connection("read", config_dir=tmp_path, **kw)
            return c.url, c.uds, c.endpoint_source

        assert endpoint(environ=env, uds="/run/flag.sock", url="http://x:1") == (
            DEFAULT_URL,
            "/run/flag.sock",
            "--uds",
        )
        assert endpoint(environ=env, url="http://127.0.0.4:1") == (
            "http://127.0.0.4:1",
            None,
            "--url",
        )
        assert endpoint(environ=env)[1:] == ("/run/env.sock", "BALLAST_UDS")
        assert endpoint(environ={"BALLAST_URL": env["BALLAST_URL"]})[0] == env["BALLAST_URL"]
        assert endpoint(environ={"BALLAST_URL": ""})[0] == "http://127.0.0.2:9001"
        assert endpoint(environ={}) == (
            "http://127.0.0.2:9001",
            None,
            str(tmp_path / "ballastd.toml"),
        )

    @pytest.mark.parametrize(
        ("bind", "url_host"),
        [
            ("0.0.0.0", "127.0.0.1"),
            ("::", "[::1]"),
            ("[::]", "[::1]"),
            ("127.0.0.1", "127.0.0.1"),
            ("::1", "[::1]"),
            ("localhost", "localhost"),
        ],
    )
    def test_wildcard_binds_map_to_loopback(self, tmp_path: Path, bind: str, url_host: str) -> None:
        assert client_host(bind) == url_host
        _write(tmp_path / "ballastd.toml", f'[api]\nhost = "{bind}"\nport = 7500\n')
        conn = resolve_connection("read", environ={}, config_dir=tmp_path)
        assert conn.url == f"http://{url_host}:7500"

    def test_config_without_api_uses_default_port(self, tmp_path: Path) -> None:
        _write(tmp_path / "ballastd.toml", render_config(UMA))
        conn = resolve_connection("read", environ={}, config_dir=tmp_path)
        assert conn.url == DEFAULT_URL
        _write(tmp_path / "ballastd.toml", 'state_dir = "s"\n')
        assert resolve_connection("read", environ={}, config_dir=tmp_path).url == DEFAULT_URL

    @pytest.mark.parametrize(
        "text", ["[api\n", '[api]\nport = "x"\n', "[api]\nport = 99999\n", "[api]\nnope = 1\n"]
    )
    def test_invalid_config_warns_and_falls_back(self, tmp_path: Path, text: str) -> None:
        _write(tmp_path / "ballastd.toml", text)
        warnings: list[str] = []
        conn = resolve_connection("read", environ={}, config_dir=tmp_path, warn=warnings.append)
        assert conn.url == DEFAULT_URL
        assert len(warnings) == 1
        assert "ignoring" in warnings[0]

    def test_token_priority_and_roles(self, tmp_path: Path) -> None:
        def token(role: Any, **kw: Any) -> tuple[str | None, str | None]:
            c = resolve_connection(role, config_dir=tmp_path, **kw)
            return c.token, c.token_source

        full = {
            "BALLAST_TOKEN": "a" * 20,
            "BALLASTD_TOKEN": "b" * 20,
            "BALLASTD_READ_TOKEN": TOKEN_R,
            "BALLASTD_MUTATE_TOKEN": TOKEN_M,
        }
        assert token("read", environ=full, token="f" * 20) == ("f" * 20, "--token")
        assert token("read", environ=full) == ("a" * 20, "BALLAST_TOKEN")
        no_client = {k: v for k, v in full.items() if k != "BALLAST_TOKEN"}
        assert token("mutate", environ=no_client) == ("b" * 20, "BALLASTD_TOKEN")
        roles = {"BALLASTD_READ_TOKEN": TOKEN_R, "BALLASTD_MUTATE_TOKEN": TOKEN_M}
        assert token("read", environ=roles) == (TOKEN_R, "BALLASTD_READ_TOKEN")
        assert token("mutate", environ=roles) == (TOKEN_M, "BALLASTD_MUTATE_TOKEN")
        # read falls back to the mutate token (mutate ⊇ read); mutate never uses READ.
        assert token("read", environ={"BALLASTD_MUTATE_TOKEN": TOKEN_M})[0] == TOKEN_M
        assert token("mutate", environ={"BALLASTD_READ_TOKEN": TOKEN_R}) == (None, None)
        # empty values are skipped; daemon token lists contribute their first entry
        assert (
            token("read", environ={"BALLAST_TOKEN": "", "BALLASTD_READ_TOKEN": TOKEN_R})[0]
            == TOKEN_R
        )
        listed = {"BALLASTD_MUTATE_TOKEN": f" ,{TOKEN_M}, {'z' * 20}"}
        assert token("mutate", environ=listed)[0] == TOKEN_M
        assert role_token_vars("read") == ("BALLASTD_READ_TOKEN", "BALLASTD_MUTATE_TOKEN")
        assert role_token_vars("mutate") == ("BALLASTD_MUTATE_TOKEN",)

    def test_user_config_dir(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        assert user_config_dir(home, {}) == home / ".config" / "ballastd"
        assert user_config_dir(home, {"XDG_CONFIG_HOME": "relative"}) == (
            home / ".config" / "ballastd"
        )
        assert user_config_dir(home, {"XDG_CONFIG_HOME": str(tmp_path / "x")}) == (
            tmp_path / "x" / "ballastd"
        )


@posix_only
class TestEnvFile:
    def test_secure_file_supplies_role_tokens(self, tmp_path: Path) -> None:
        env = _write(
            tmp_path / "ballastd.env",
            f"# daemon tokens\nBALLASTD_READ_TOKEN={TOKEN_R}\n"
            f"BALLASTD_MUTATE_TOKEN='{TOKEN_M}'\nOTHER_SECRET=hunter2hunter2\n",
        )
        warnings: list[str] = []
        read = resolve_connection("read", environ={}, config_dir=tmp_path, warn=warnings.append)
        assert read.token == TOKEN_R
        assert read.token_source == f"{env}:BALLASTD_READ_TOKEN"
        mutate = resolve_connection("mutate", environ={}, config_dir=tmp_path)
        assert mutate.token == TOKEN_M
        assert warnings == []  # unknown keys are skipped silently, never named
        # the environment still wins over the file
        conn = resolve_connection(
            "read", environ={"BALLASTD_READ_TOKEN": "e" * 20}, config_dir=tmp_path
        )
        assert conn.token == "e" * 20
        assert "BALLASTD_READ_TOKEN" not in os.environ  # never exported

    def test_client_token_in_file_beats_role_tokens(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "ballastd.env", f"BALLASTD_READ_TOKEN={TOKEN_R}\nBALLAST_TOKEN={SECRET}\n"
        )
        assert resolve_connection("read", environ={}, config_dir=tmp_path).token == SECRET

    @pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
    def test_insecure_mode_is_ignored_without_leaking(self, tmp_path: Path, mode: int) -> None:
        _write(tmp_path / "ballastd.env", f"BALLASTD_READ_TOKEN={SECRET}\n", mode)
        warnings: list[str] = []
        conn = resolve_connection("read", environ={}, config_dir=tmp_path, warn=warnings.append)
        assert conn.token is None
        assert len(warnings) == 1
        assert SECRET not in warnings[0]
        assert "not using tokens" in warnings[0]

    def test_symlink_is_refused(self, tmp_path: Path) -> None:
        real = _write(tmp_path / "real.env", f"BALLASTD_READ_TOKEN={SECRET}\n")
        (tmp_path / "ballastd.env").symlink_to(real)
        warnings: list[str] = []
        conn = resolve_connection("read", environ={}, config_dir=tmp_path, warn=warnings.append)
        assert conn.token is None
        assert "symbolic link" in warnings[0]
        assert SECRET not in "".join(warnings)
        (tmp_path / "dangling.env").symlink_to(tmp_path / "nowhere")
        (tmp_path / "ballastd.env").unlink()
        (tmp_path / "ballastd.env").symlink_to(tmp_path / "nowhere")
        warnings.clear()
        assert resolve_connection("read", environ={}, config_dir=tmp_path, warn=warnings.append)
        assert len(warnings) == 1

    def test_directory_oversize_and_malformed(self, tmp_path: Path) -> None:
        (tmp_path / "ballastd.env").mkdir()
        warnings: list[str] = []
        resolve_connection("read", environ={}, config_dir=tmp_path, warn=warnings.append)
        assert len(warnings) == 1
        (tmp_path / "ballastd.env").rmdir()
        _write(tmp_path / "ballastd.env", "X=" + "y" * (64 * 1024 + 1) + "\n")
        warnings.clear()
        resolve_connection("read", environ={}, config_dir=tmp_path, warn=warnings.append)
        assert len(warnings) == 1
        _write(tmp_path / "ballastd.env", f"{SECRET}\n")  # a bare token line, no KEY=
        warnings.clear()
        conn = resolve_connection("read", environ={}, config_dir=tmp_path, warn=warnings.append)
        assert conn.token is None
        assert len(warnings) == 1
        assert SECRET not in warnings[0]

    def test_missing_file_is_silent(self, tmp_path: Path) -> None:
        warnings: list[str] = []
        resolve_connection("mutate", environ={}, config_dir=tmp_path, warn=warnings.append)
        assert warnings == []


# -- a recording stub daemon -----------------------------------------------------------


@dataclass
class Stub:
    """Loopback HTTP stub: ``routes[(METHOD, path-prefix)] = (status, json)``."""

    routes: dict[tuple[str, str], tuple[int, Any]] = field(default_factory=dict)
    seen: list[tuple[str, str, str | None, Any]] = field(default_factory=list)
    server: ThreadingHTTPServer | None = None

    @property
    def url(self) -> str:
        assert self.server is not None
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def port(self) -> int:
        assert self.server is not None
        return int(self.server.server_address[1])

    def last_auth(self) -> str | None:
        return self.seen[-1][2]

    def calls(self, method: str | None = None) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _, _ in self.seen if method in (None, m)]


@pytest.fixture
def stub() -> Iterator[Stub]:
    state = Stub()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw) if raw else None
            state.seen.append((self.command, self.path, self.headers.get("authorization"), body))
            matches = [
                (prefix, reply)
                for (method, prefix), reply in state.routes.items()
                if method == self.command and self.path.startswith(prefix)
            ]
            status, payload = max(matches, key=lambda m: len(m[0]))[1] if matches else (404, {})
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = _serve  # noqa: N815

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.server = server
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("BALLASTD_CONFIG", raising=False)
    return home / ".config" / "ballastd"


STATUS: dict[str, Any] = {
    "version": "0",
    "pools": [],
    "workloads": [],
    "leases": [],
    "reservations": [],
}


def _reservation(rid: str = "rsv-1", ttl_s: float = 300.0) -> dict[str, Any]:
    return {
        "reservation_id": rid,
        "pool": "unified",
        "bytes": 12 * 2**30,
        "owner": "me",
        "label": None,
        "ttl_s": ttl_s,
        "created_at_ns": 1,
        "renewed_at_ns": 1,
        "expires_at_ns": 2,
        "expires_in_s": ttl_s,
    }


@posix_only
def test_cli_discovers_daemon_and_token_from_user_files(xdg: Path, stub: Stub) -> None:
    stub.routes[("GET", "/status")] = (200, STATUS)
    stub.routes[("GET", "/ready")] = (200, {"ready": True, "checks": {}})
    stub.routes[("POST", "/drain")] = (
        200,
        {
            "ok": True,
            "released_leases": [],
            "released_reservations": [],
            "stopped_workloads": [],
            "errors": [],
        },
    )
    _write(xdg / "ballastd.toml", f'[api]\nhost = "0.0.0.0"\nport = {stub.port}\n')
    _write(
        xdg / "ballastd.env", f"BALLASTD_READ_TOKEN={TOKEN_R}\nBALLASTD_MUTATE_TOKEN={TOKEN_M}\n"
    )

    status = CliRunner().invoke(main, ["status", "--json"])
    assert status.exit_code == 0, status.output
    drain = CliRunner().invoke(main, ["drain"])
    assert drain.exit_code == 0, drain.output
    assert "drain: ok" in drain.output
    assert [(m, p, a) for m, p, a, _ in stub.seen] == [
        ("GET", "/status", f"Bearer {TOKEN_R}"),
        ("GET", "/ready", f"Bearer {TOKEN_R}"),
        ("POST", "/drain", f"Bearer {TOKEN_M}"),
    ]
    assert stub.seen[-1][3] == {"close": False}

    # an explicit flag overrides everything; an insecure file is ignored, value unseen
    flag = CliRunner().invoke(main, ["status", "--json", "--token", "t" * 20])
    assert flag.exit_code == 0
    assert stub.last_auth() == f"Bearer {'t' * 20}"
    (xdg / "ballastd.env").chmod(0o644)
    insecure = CliRunner().invoke(main, ["status", "--json"])
    assert insecure.exit_code == 0
    assert stub.last_auth() is None
    assert "not using tokens" in insecure.stderr
    assert TOKEN_R not in insecure.output


def test_cli_env_vars_beat_config(xdg: Path, stub: Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    stub.routes[("GET", "/status")] = (200, STATUS)
    stub.routes[("GET", "/ready")] = (200, {"ready": True, "checks": {}})
    _write(xdg / "ballastd.toml", "[api]\nport = 1\n")  # nothing listens there
    monkeypatch.setenv("BALLAST_URL", stub.url)
    monkeypatch.setenv("BALLASTD_MUTATE_TOKEN", TOKEN_M)
    result = CliRunner().invoke(main, ["status", "--json"])
    assert result.exit_code == 0, result.output
    assert stub.seen[-1][2] == f"Bearer {TOKEN_M}"  # read role falls back to mutate
    monkeypatch.delenv("BALLAST_URL")
    unreachable = CliRunner().invoke(main, ["status", "--json"])
    assert unreachable.exit_code == EXIT_UNREACHABLE


def test_cli_drain_errors_exit_nonzero(stub: Stub) -> None:
    stub.routes[("POST", "/drain")] = (
        200,
        {
            "ok": False,
            "released_leases": [],
            "released_reservations": ["rsv-1"],
            "stopped_workloads": [],
            "errors": [
                {
                    "kind": "lease",
                    "id": "lease-1",
                    "workload_id": "w",
                    "code": "release_unverified",
                    "message": "scope still populated",
                }
            ],
        },
    )
    human = CliRunner().invoke(main, ["drain", "--url", stub.url, "--close"])
    assert human.exit_code == EXIT_FAILED
    assert "lease lease-1: release_unverified" in human.output
    assert stub.seen[-1][3] == {"close": True}
    as_json = CliRunner().invoke(main, ["drain", "--url", stub.url, "--json"])
    assert as_json.exit_code == EXIT_FAILED
    assert json.loads(as_json.stdout)["errors"][0]["id"] == "lease-1"
    stub.routes[("POST", "/drain")] = (
        403,
        {"error": {"code": "forbidden", "message": "mutate scope", "details": None}},
    )
    assert CliRunner().invoke(main, ["drain", "--url", stub.url]).exit_code == 5


def test_cli_reservations_list(stub: Stub) -> None:
    stub.routes[("GET", "/reservations")] = (200, [_reservation()])
    out = CliRunner().invoke(main, ["reservations", "--url", stub.url])
    assert out.exit_code == 0, out.output
    assert "reservations: 1" in out.output
    assert "rsv-1" in out.output
    as_json = CliRunner().invoke(main, ["reservations", "--url", stub.url, "--json"])
    assert json.loads(as_json.stdout)[0]["reservation_id"] == "rsv-1"


# -- ballast reserve -------------------------------------------------------------------


def test_parse_size_and_renew_interval() -> None:
    assert parse_size("12GiB") == 12 * 2**30
    assert parse_size("4096") == 4096
    for bad in ("0", "0GiB", "-1", "lots", "1.5", ""):
        with pytest.raises(ValueError, match="size"):
            parse_size(bad)
    assert default_renew_interval(300) == 60.0
    assert default_renew_interval(30) == 10.0
    assert default_renew_interval(0.01) == 0.05


@pytest.mark.parametrize(
    ("args", "fragment"),
    [
        (["lots"], "size"),
        (["0"], "size"),
        (["1GiB", "--ttl", "1", "--renew-every", "1"], "shorter than --ttl"),
        (["1GiB", "--ttl", "100000"], "at most"),
        (["1GiB", "--ttl", "0"], ""),
        (["1GiB", "--json", "--", "true"], ""),
    ],
)
def test_cli_reserve_invalid_arguments(stub: Stub, args: list[str], fragment: str) -> None:
    result = CliRunner().invoke(main, ["reserve", *args, "--url", stub.url])
    assert result.exit_code == EXIT_INVALID, result.output
    assert fragment in result.output
    assert stub.seen == []


def test_cli_reserve_runs_command_and_releases(stub: Stub, tmp_path: Path) -> None:
    stub.routes[("POST", "/reservations")] = (201, {"reservation": _reservation(), "evicted": []})
    stub.routes[("POST", "/reservations/rsv-1/renew")] = (200, _reservation())
    stub.routes[("DELETE", "/reservations/rsv-1")] = (200, _reservation())
    out = tmp_path / "env.txt"
    script = (
        "import os, sys, time; time.sleep(0.3); "
        "open(sys.argv[1], 'w').write(os.environ['BALLAST_RESERVATION_ID'] + ' ' + "
        "os.environ['BALLAST_RESERVATION_BYTES']); raise SystemExit(9)"
    )
    result = CliRunner().invoke(
        main,
        ["reserve", "12GiB", "--url", stub.url, "--owner", "me", "--ttl", "30",
         "--renew-every", "0.05", "--label", "render", "--no-evict",
         "--", sys.executable, "-c", script, str(out)],
    )  # fmt: skip
    assert result.exit_code == 9, result.output
    assert out.read_text() == f"rsv-1 {12 * 2**30}"
    assert "reserved 12.00GiB on unified as rsv-1" in result.stderr
    assert "released rsv-1" in result.stderr
    create = stub.seen[0]
    assert create[:2] == ("POST", "/reservations")
    assert create[3] == {
        "bytes": 12 * 2**30,
        "owner": "me",
        "ttl_s": 30.0,
        "evict": False,
        "label": "render",
    }
    assert ("POST", "/reservations/rsv-1/renew") in stub.calls()
    assert stub.calls()[-1] == ("DELETE", "/reservations/rsv-1")
    assert stub.seen[-1][3] == {"owner": "me"}


def test_cli_reserve_refused_and_not_executable(stub: Stub) -> None:
    stub.routes[("POST", "/reservations")] = (
        409,
        {"error": {"code": "insufficient_memory", "message": "no room", "details": None}},
    )
    refused = CliRunner().invoke(main, ["reserve", "1GiB", "--url", stub.url, "--", "true"])
    assert refused.exit_code == EXIT_REFUSED
    assert stub.calls("DELETE") == []

    stub.routes[("POST", "/reservations")] = (201, {"reservation": _reservation(), "evicted": []})
    stub.routes[("DELETE", "/reservations/rsv-1")] = (200, _reservation())
    missing = CliRunner().invoke(
        main, ["reserve", "1GiB", "--url", stub.url, "--", "/nonexistent/nope"]
    )
    assert missing.exit_code == 127
    assert stub.calls()[-1] == ("DELETE", "/reservations/rsv-1")


def test_cli_reserve_lost_reservation(stub: Stub) -> None:
    stub.routes[("POST", "/reservations")] = (201, {"reservation": _reservation(), "evicted": []})
    stub.routes[("POST", "/reservations/rsv-1/renew")] = (
        410,
        {"error": {"code": "reservation_expired", "message": "gone", "details": None}},
    )
    result = CliRunner().invoke(
        main,
        ["reserve", "1GiB", "--url", stub.url, "--renew-every", "0.05", "--",
         sys.executable, "-c", "import time; time.sleep(30)"],
    )  # fmt: skip
    assert result.exit_code == EXIT_LEASE_LOST, result.output
    assert "reservation lost" in result.stderr
    assert stub.calls("DELETE") == []  # nothing left to release


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_cli_reserve_hold_until_sigterm(stub: Stub, tmp_path: Path) -> None:
    stub.routes[("POST", "/reservations")] = (201, {"reservation": _reservation(), "evicted": []})
    stub.routes[("POST", "/reservations/rsv-1/renew")] = (200, _reservation())
    stub.routes[("DELETE", "/reservations/rsv-1")] = (200, _reservation())
    env = {**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    proc = subprocess.Popen(  # noqa: S603 - our own CLI
        [sys.executable, "-m", "ballastd", "reserve", "2GiB", "--url", stub.url, "--owner", "me"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    deadline = time.monotonic() + 20
    while not stub.calls("POST") and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.2)
    assert proc.poll() is None  # holding
    proc.send_signal(signal.SIGTERM)
    _, err = proc.communicate(timeout=20)
    assert proc.returncode == 128 + signal.SIGTERM, err
    assert "released rsv-1" in err
    assert stub.calls()[-1] == ("DELETE", "/reservations/rsv-1")


# -- service: [api] alignment and uninstall --drain ------------------------------------


def _spec(**kw: Any) -> ServiceSpec:
    values: dict[str, Any] = {
        "platform": "systemd",
        "scope": "user",
        "executable": Path("/opt/ballast/bin/ballast"),
        "config": Path("/etc/ballastd/ballastd.toml"),
        **kw,
    }
    return ServiceSpec(**values)


def test_align_with_config() -> None:
    api = ApiConfig(host="127.0.0.1", port=7433)
    same, notes = _align_with_config(_spec(host="127.0.0.1", port=7433), api)
    assert (same.host, same.port, notes) == (None, None, [])
    untouched, notes = _align_with_config(_spec(), api)
    assert (untouched.host, untouched.port, notes) == (None, None, [])
    differs, notes = _align_with_config(_spec(port=9000), api)
    assert differs.port == 9000
    assert len(notes) == 1
    assert "--port 9000 overrides port = 7433" in notes[0]


def test_service_install_dry_run_notes_port_drift(
    xdg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(svc, "run_command", lambda argv: calls.append(list(argv)))
    _write(xdg / "ballastd.toml", render_config(UMA, state_dir="state"), 0o644)
    exe = "/opt/ballast/bin/ballast"
    drift = CliRunner().invoke(
        main,
        ["service", "install", "--dry-run", "--json", "--platform", "systemd",
         "--executable", exe, "--port", "9000"],
    )  # fmt: skip
    assert drift.exit_code == 0, drift.output
    data = json.loads(drift.stdout)
    assert any("--port 9000 overrides port = 7433" in n for n in data["notes"])
    aligned = CliRunner().invoke(
        main,
        ["service", "print", "--platform", "systemd", "--executable", exe, "--port", "7433"],
    )
    assert aligned.exit_code == 0, aligned.output
    assert "--port" not in aligned.stdout  # equal to the config: the config stays the source
    assert calls == []


class _Runner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: Any) -> CommandResult:
        self.calls.append(list(argv))
        return CommandResult(0, "", "")


@pytest.fixture
def installed(xdg: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, _Runner]:
    if sys.platform != "linux" or os.geteuid() == 0:
        pytest.skip("user-scope systemd flow")
    runner = _Runner()
    monkeypatch.setattr(svc, "run_command", runner)
    unit = xdg.parent / "systemd" / "user" / "ballastd.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(render_systemd_unit(_spec(config=xdg / "ballastd.toml")))
    return unit, runner


DRAINED = {
    "ok": True,
    "released_leases": [{"lease_id": "lease-1", "workload_id": "w", "owner": "o"}],
    "released_reservations": ["rsv-1"],
    "stopped_workloads": ["w"],
    "errors": [],
}


def test_uninstall_drain_then_remove(installed: tuple[Path, _Runner], stub: Stub) -> None:
    unit, runner = installed
    stub.routes[("POST", "/drain")] = (200, DRAINED)
    result = CliRunner().invoke(
        main,
        ["service", "uninstall", "--platform", "systemd", "--drain", "--url", stub.url,
         "--token", TOKEN_M, "--json"],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["drain"]["released_reservations"] == ["rsv-1"]
    assert any("1 lease(s) and 1 reservation(s)" in n for n in data["notes"])
    assert not any("keep running" in n for n in data["notes"])
    assert stub.seen == [("POST", "/drain", f"Bearer {TOKEN_M}", {"close": True})]
    assert not unit.exists()
    assert ["systemctl", "--user", "disable", "--now", "ballastd.service"] in runner.calls


def test_uninstall_drain_fails_closed(installed: tuple[Path, _Runner], stub: Stub) -> None:
    unit, runner = installed
    stub.routes[("POST", "/drain")] = (200, {**DRAINED, "ok": False, "errors": [
        {"kind": "lease", "id": "lease-1", "workload_id": "w", "code": "release_unverified",
         "message": "scope still populated"},
    ]})  # fmt: skip
    args = ["service", "uninstall", "--platform", "systemd", "--drain", "--url", stub.url]
    refused = CliRunner().invoke(main, [*args, "--json"])
    assert refused.exit_code == EXIT_FAILED, refused.output
    assert json.loads(refused.stdout)["error"]["code"] == "drain_failed"
    assert unit.exists()
    assert runner.calls == []

    forced = CliRunner().invoke(main, [*args, "--force", "--json"])
    assert forced.exit_code == 0, forced.output
    assert any("unreleased" in n for n in json.loads(forced.stdout)["notes"])
    assert not unit.exists()


def test_uninstall_drain_unreachable_daemon(installed: tuple[Path, _Runner]) -> None:
    unit, runner = installed
    args = [
        "service",
        "uninstall",
        "--platform",
        "systemd",
        "--drain",
        "--url",
        "http://127.0.0.1:1",
    ]
    refused = CliRunner().invoke(main, args)
    assert refused.exit_code == EXIT_UNREACHABLE, refused.output
    assert "--force" in refused.output
    assert unit.exists()
    assert runner.calls == []
    forced = CliRunner().invoke(main, [*args, "--force"])
    assert forced.exit_code == 0, forced.output
    assert not unit.exists()


def test_uninstall_drain_api_refusal_and_dry_run(
    installed: tuple[Path, _Runner], stub: Stub
) -> None:
    unit, runner = installed
    stub.routes[("POST", "/drain")] = (
        403,
        {"error": {"code": "forbidden", "message": "mutate scope required", "details": None}},
    )
    base = ["service", "uninstall", "--platform", "systemd", "--drain", "--url", stub.url]
    denied = CliRunner().invoke(main, base)
    assert denied.exit_code == 5
    assert unit.exists()
    dry = CliRunner().invoke(main, [*base, "--dry-run", "--json"])
    assert dry.exit_code == 0, dry.output
    assert any("would drain" in n for n in json.loads(dry.stdout)["notes"])
    assert len(stub.seen) == 1  # the dry run never called the daemon
    assert unit.exists()
    assert runner.calls == []


def test_uninstall_without_drain_is_unchanged(installed: tuple[Path, _Runner], stub: Stub) -> None:
    unit, _ = installed
    result = CliRunner().invoke(main, ["service", "uninstall", "--platform", "systemd", "--json"])
    assert result.exit_code == 0, result.output
    assert "drain" not in json.loads(result.stdout)
    assert stub.seen == []
    assert not unit.exists()
