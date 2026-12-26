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

from ballastd import cli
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
        return [(m, p) for m, p, _, _ in self.decisions() if method in (None, m)]

    def decisions(self) -> list[tuple[str, str, str | None, Any]]:
        """All requests but the look at the settings that say how to find an owner."""
        return [each for each in self.seen if each[:2] != ("GET", "/ownership")]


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


def _pool_status(reserved: int, observed_headroom: int) -> dict[str, Any]:
    gib = 2**30
    headroom = observed_headroom - reserved
    return {
        "pool": "unified",
        "kind": "unified",
        "capacity_bytes": 64 * gib,
        "floor_bytes": 4 * gib,
        "observed_available_bytes": 50 * gib,
        "release_credit_bytes": 0,
        "debt_bytes": 2 * gib,
        "observed_headroom_bytes": observed_headroom * gib,
        "headroom_bytes": headroom * gib,
        "admissible_bytes": (headroom - 4) * gib,
        "reserved_bytes": reserved * gib,
    }


def _status_with(*pools: dict[str, Any]) -> dict[str, Any]:
    psi = {"enabled": False}
    return {**STATUS, "driver": "fake", "generation": 1, "pools": list(pools), "psi": psi}


@pytest.mark.parametrize("reserved", [0, 12])
def test_status_shows_observed_and_conservative_headroom(
    xdg: Path, stub: Stub, reserved: int
) -> None:
    data = _status_with(_pool_status(reserved, 48))
    stub.routes[("GET", "/status")] = (200, data)
    stub.routes[("GET", "/ready")] = (200, {"ready": True, "checks": {}})

    human = CliRunner().invoke(main, ["status", "--url", stub.url])
    assert human.exit_code == 0, human.output
    (line,) = [x for x in human.output.splitlines() if x.startswith("  unified")]
    figures = dict(t.split("=", 1) for t in line.split() if "=" in t)
    expected = {
        "available": "50.00GiB",
        "floor": "4.00GiB",
        "debt": "2.00GiB",
        "reserved": f"{reserved}.00GiB",
        "headroom": f"{48 - reserved}.00GiB",
        "admissible": f"{44 - reserved}.00GiB",
    }
    if reserved:
        expected["observed_headroom"] = "48.00GiB"
        expected["reservation_debt"] = "12.00GiB"  # an older daemon attributes nothing
    assert figures == expected
    notes = [x for x in human.output.splitlines() if "conservative admission bound" in x]
    assert len(notes) == (1 if reserved else 0)

    as_json = CliRunner().invoke(main, ["status", "--url", stub.url, "--json"])
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.output)["pools"] == data["pools"]


def test_status_notes_reservations_once_and_tolerates_older_daemons(xdg: Path, stub: Stub) -> None:
    old = _pool_status(3, 48)
    for key in ("capacity_bytes", "observed_headroom_bytes", "admissible_bytes"):
        del old[key]
    data = _status_with(old, {**_pool_status(5, 48), "pool": "other"})
    stub.routes[("GET", "/status")] = (200, data)
    stub.routes[("GET", "/ready")] = (200, {"ready": True, "checks": {}})
    result = CliRunner().invoke(main, ["status", "--url", stub.url])
    assert result.exit_code == 0, result.output
    assert (
        "headroom=45.00GiB admissible=- reservation_debt=3.00GiB observed_headroom=-"
        in result.output
    )
    assert result.output.count("conservative admission bound") == 1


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
    # The 0.05s floor never pushes the period to (or past) the TTL.
    assert default_renew_interval(0.06) == 0.03
    assert default_renew_interval(0.05) == 0.025
    assert default_renew_interval(0.01) == 0.005
    for ttl in (0.001, 0.02, 0.05, 0.1, 0.15, 1.0, 180.0, 86400.0):
        assert 0 < default_renew_interval(ttl) < ttl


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
    """The release is sent once; a renewal that was already on its way may arrive after it."""
    renew, release = ("POST", "/reservations/rsv-1/renew"), ("DELETE", "/reservations/rsv-1")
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
    create = stub.decisions()[0]
    assert create[:2] == ("POST", "/reservations")
    assert create[3] == {
        "bytes": 12 * 2**30,
        "owner": "me",
        "ttl_s": 30.0,
        "evict": False,
        "label": "render",
    }
    assert stub.calls("DELETE") == [release]
    released = stub.calls().index(release)
    assert renew in stub.calls()[:released]
    assert stub.calls()[released + 1 :] in ([], [renew])
    assert stub.decisions()[released][3] == {"owner": "me"}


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


PID = 4242
CLOSE = {"close": True, "expected_pid": PID}
ASKED = ("GET", f"/health?pid={PID}", None, None)
HEALTHY = {"status": "ok", "version": "0", "pid_matches": True}


def _runs_the_service(stub: Stub) -> None:
    stub.routes[("GET", "/health")] = (200, HEALTHY)
    stub.routes[("POST", "/drain")] = (200, DRAINED)


class _Runner:
    """A service manager that runs the daemon with :data:`PID`. ``calls`` are its changes."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.shown = f"ActiveState=active\nMainPID={PID}\n"

    def __call__(self, argv: Any) -> CommandResult:
        if "show" in argv:
            return CommandResult(0, self.shown, "")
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


def _uninstall(*options: str) -> Any:
    args = ["service", "uninstall", "--platform", "systemd", "--drain", "--json"]
    return CliRunner().invoke(main, [*args, *options])


@pytest.mark.parametrize("name", ["BALLAST_URL", "BALLAST_UDS"])
@pytest.mark.parametrize("overrides", [{}, {"port": 0}, {"host": "127.0.0.1", "port": 0}])
def test_uninstall_drains_the_daemon_that_the_installed_service_runs(
    installed: tuple[Path, _Runner],
    tmp_path: Path,
    xdg: Path,
    stub: Stub,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str,
    overrides: dict[str, Any],
) -> None:
    """Whatever the terminal is set up for, and wherever another daemon is configured."""
    unit, _ = installed
    _runs_the_service(stub)
    config, tokens = tmp_path / "a $b" / "c%d.toml", tmp_path / 'my "own".env'
    config.parent.mkdir()
    _write(xdg / "ballastd.toml", "[api]\nport = 1\n")
    _write(xdg / "ballastd.env", "BALLASTD_MUTATE_TOKEN=" + "u" * 24 + "\n")
    _write(config, f"[api]\nport = {1 if overrides else stub.port}\n")
    _write(tokens, f"BALLASTD_MUTATE_TOKEN={SECRET}\n")
    if overrides:
        overrides = {**overrides, "port": stub.port}
    unit.write_text(render_systemd_unit(_spec(config=config, env_file=tokens, **overrides)))
    monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.setenv("BALLASTD_TOKEN", TOKEN_M)
    result = _uninstall()
    assert result.exit_code == 0, result.output
    assert stub.seen == [ASKED, ("POST", "/drain", f"Bearer {SECRET}", CLOSE)]
    assert name in result.stderr
    assert TOKEN_M not in result.output
    assert not unit.exists()


@pytest.mark.parametrize("given_by", ["flag", "environment", None])
def test_uninstall_takes_a_token_from_elsewhere_if_the_service_has_no_file(
    installed: tuple[Path, _Runner],
    xdg: Path,
    stub: Stub,
    monkeypatch: pytest.MonkeyPatch,
    given_by: str | None,
) -> None:
    _runs_the_service(stub)
    _write(xdg / "ballastd.toml", f"[api]\nport = {stub.port}\n")
    if given_by == "environment":
        monkeypatch.setenv("BALLASTD_MUTATE_TOKEN", TOKEN_M)
    result = _uninstall(*(["--token", TOKEN_M] if given_by == "flag" else []))
    assert result.exit_code == 0, result.output
    sent = None if given_by is None else f"Bearer {TOKEN_M}"
    assert stub.seen == [ASKED, ("POST", "/drain", sent, CLOSE)]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("ExecStart=", "ExecStart=\nExecStart="),
        ("--config", "--port 9 --config"),
        ("--config", "--no-tcp --config"),
        (" serve", "  serve"),
        ("ballastd.toml", "missing.toml"),
        ("ballastd.toml", "broken.toml"),
        ("", ""),
    ],
)
def test_uninstall_does_not_guess_which_daemon_to_drain(
    installed: tuple[Path, _Runner], xdg: Path, stub: Stub, old: str, new: str
) -> None:
    unit, runner = installed
    _runs_the_service(stub)
    _write(xdg / "ballastd.toml", f"[api]\nport = {stub.port}\n")
    _write(xdg / "broken.toml", "[api\n")
    if old:
        lines = unit.read_text().splitlines()
        edited = [line.replace(old, new) if "ExecStart=" in line else line for line in lines]
        unit.write_text("\n".join(edited))
    else:
        added = unit.with_name(f"{unit.name}.d")
        added.mkdir()
        (added / "override.conf").write_text("[Service]\nExecStart=\nExecStart=/x serve\n")
    refused = _uninstall()
    assert refused.exit_code == EXIT_FAILED, refused.output
    error = json.loads(refused.stdout)["error"]
    assert error["code"] == "drain_failed"
    assert "--url" in error["message"]
    assert unit.exists()
    assert runner.calls == []
    assert stub.seen == []
    named = _uninstall("--url", stub.url)
    assert named.exit_code == 0, named.output
    assert len(stub.seen) == 1


@pytest.mark.parametrize(
    "shown", ["ActiveState=active\nMainPID=0", "ActiveState=failed\nMainPID=7"]
)
def test_uninstall_drains_nothing_for_a_service_that_is_not_running(
    installed: tuple[Path, _Runner], xdg: Path, stub: Stub, shown: str
) -> None:
    """Whoever has its address then is another daemon."""
    unit, runner = installed
    runner.shown = shown
    _write(xdg / "ballastd.toml", f"[api]\nport = {stub.port}\n")
    refused = _uninstall()
    assert refused.exit_code == EXIT_FAILED, refused.output
    assert "not running" in json.loads(refused.stdout)["error"]["message"]
    assert stub.seen == []
    assert unit.exists()


@pytest.mark.parametrize("option", ["--url", "--uds"])
def test_uninstall_sends_a_named_daemon_no_token_of_another_one(
    installed: tuple[Path, _Runner], stub: Stub, monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    _runs_the_service(stub)
    monkeypatch.setenv("BALLAST_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("BALLASTD_TOKEN", TOKEN_M)
    made: list[tuple[str | None, str | None]] = []
    make = cli._make_client

    def note(url: str, uds: str | None, token: str | None, *args: Any, **kw: Any) -> Any:
        made.append((uds, token))
        return make(stub.url, None, token, *args, **kw)

    monkeypatch.setattr(cli, "_make_client", note)
    result = _uninstall(option, stub.url)
    assert result.exit_code == 0, result.output
    assert made == [(None if option == "--url" else stub.url, None)]
    assert stub.seen == [("POST", "/drain", None, {"close": True})]


def test_uninstall_by_force_goes_on_if_the_daemon_is_unknown(
    installed: tuple[Path, _Runner], stub: Stub
) -> None:
    unit, _ = installed
    result = _uninstall("--force")
    assert result.exit_code == 0, result.output
    assert any("drain skipped" in note for note in json.loads(result.stdout)["notes"])
    assert stub.seen == []
    assert not unit.exists()


@pytest.mark.parametrize("health", [(200, {**HEALTHY, "pid_matches": False}), (200, {}), (404, {})])
def test_uninstall_gives_no_token_to_another_daemon(
    installed: tuple[Path, _Runner], xdg: Path, stub: Stub, health: tuple[int, Any]
) -> None:
    """The config was edited after the service had been started."""
    unit, runner = installed
    _runs_the_service(stub)
    stub.routes[("GET", "/health")] = health
    _write(xdg / "ballastd.toml", f"[api]\nport = {stub.port}\n")
    assert _uninstall("--token", TOKEN_M).exit_code != 0
    assert stub.seen == [ASKED]
    assert unit.exists()
    assert runner.calls == []


@pytest.mark.parametrize("answer", [{}, None, [], {**DRAINED, "ok": False}, {**DRAINED, "x": 1}])
def test_uninstall_needs_the_answer_of_a_drain(
    installed: tuple[Path, _Runner], stub: Stub, answer: Any
) -> None:
    unit, runner = installed
    stub.routes[("POST", "/drain")] = (200, answer)
    refused = _uninstall("--url", stub.url)
    assert refused.exit_code == EXIT_FAILED, refused.output
    assert json.loads(refused.stdout)["error"]["code"] == "drain_failed"
    assert unit.exists()
    assert runner.calls == []
    assert _uninstall("--url", stub.url, "--force").exit_code == 0


def test_uninstall_drain_fails_closed(installed: tuple[Path, _Runner], stub: Stub) -> None:
    unit, runner = installed
    stub.routes[("POST", "/drain")] = (200, {**DRAINED, "ok": False, "errors": [
        {"kind": "lease", "id": "lease-1", "workload_id": "w", "code": "release_unverified",
         "message": "scope still populated"},
    ]})  # fmt: skip
    args = ["service", "uninstall", "--platform", "systemd", "--drain", "--url", stub.url]
    refused = CliRunner().invoke(main, [*args, "--json"])
    assert refused.exit_code == EXIT_FAILED, refused.output
    error = json.loads(refused.stdout)["error"]
    assert error["code"] == "drain_failed"
    assert error["details"]["drain"]["errors"][0]["id"] == "lease-1"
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


# -- regression: interrogate findings on 4e9baf7 ---------------------------------------


@posix_only
class TestEnvFileOnlyForLocalDaemon:
    """The user's ballastd.env tokens never go to an endpoint the caller pointed elsewhere."""

    def _files(self, directory: Path) -> None:
        _write(directory / "ballastd.toml", "[api]\nport = 7500\n")
        _write(directory / "ballastd.env", f"BALLASTD_MUTATE_TOKEN={SECRET}\n")

    @pytest.mark.parametrize(
        ("kw", "environ"),
        [
            ({"url": "http://203.0.113.9:7433"}, {}),
            ({"uds": "/run/elsewhere.sock"}, {}),
            ({}, {"BALLAST_URL": "http://203.0.113.9:7433"}),
            ({}, {"BALLAST_UDS": "/run/elsewhere.sock"}),
            # even an explicit URL equal to the local one: the caller chose it
            ({"url": "http://127.0.0.1:7500"}, {}),
        ],
    )
    def test_explicit_endpoint_never_gets_file_tokens(
        self, tmp_path: Path, kw: dict[str, str], environ: dict[str, str]
    ) -> None:
        self._files(tmp_path)
        conn = resolve_connection(
            "mutate", url=kw.get("url"), uds=kw.get("uds"), environ=environ, config_dir=tmp_path
        )
        assert conn.token is None
        assert conn.token_source is None

    def test_explicit_endpoint_still_uses_flags_and_env(self, tmp_path: Path) -> None:
        self._files(tmp_path)
        url = "http://203.0.113.9:7433"
        assert (
            resolve_connection(
                "mutate", url=url, token="t" * 20, environ={}, config_dir=tmp_path
            ).token
            == "t" * 20
        )
        env = {"BALLASTD_MUTATE_TOKEN": "e" * 20}
        assert resolve_connection("mutate", url=url, environ=env, config_dir=tmp_path).token == (
            "e" * 20
        )

    def test_local_config_and_default_endpoints_get_file_tokens(self, tmp_path: Path) -> None:
        self._files(tmp_path)
        from_config = resolve_connection("mutate", environ={}, config_dir=tmp_path)
        assert (from_config.url, from_config.token) == ("http://127.0.0.1:7500", SECRET)
        (tmp_path / "ballastd.toml").unlink()
        default = resolve_connection("mutate", environ={}, config_dir=tmp_path)
        assert (default.url, default.endpoint_source, default.token) == (
            DEFAULT_URL,
            "default",
            SECRET,
        )

    def test_cli_explicit_url_sends_no_file_token(self, xdg: Path, stub: Stub) -> None:
        stub.routes[("GET", "/status")] = (200, STATUS)
        stub.routes[("GET", "/ready")] = (200, {"ready": True, "checks": {}})
        _write(xdg / "ballastd.env", f"BALLASTD_READ_TOKEN={SECRET}\n")
        result = CliRunner().invoke(main, ["status", "--json", "--url", stub.url])
        assert result.exit_code == 0, result.output
        assert [a for _, _, a, _ in stub.seen] == [None, None]


@pytest.mark.parametrize(
    ("bind", "url_host"),
    [
        ("0::0", "[::1]"),
        ("0:0:0:0:0:0:0:0", "[::1]"),
        ("[0::]", "[::1]"),
        ("::0", "[::1]"),
        ("0.0.0.0", "127.0.0.1"),
        ("", "127.0.0.1"),
        ("::ffff:127.0.0.1", "[::ffff:127.0.0.1]"),
        ("example.test", "example.test"),
    ],
)
def test_client_host_maps_every_unspecified_spelling(bind: str, url_host: str) -> None:
    assert client_host(bind) == url_host


def test_status_state_never_resolves_a_daemon(
    xdg: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ballastd import cli  # noqa: PLC0415
    from ballastd.store import DB_FILENAME, StateStore  # noqa: PLC0415

    def boom(*_: object, **__: object) -> None:
        raise AssertionError("status --state must not resolve a daemon connection")

    monkeypatch.setattr(cli, "resolve_connection", boom)
    _write(xdg / "ballastd.toml", "[api\n")  # would warn if it were read
    db = tmp_path / DB_FILENAME
    StateStore.create(db).close()
    result = CliRunner().invoke(main, ["status", "--state", str(db), "--json"])
    assert result.exit_code == 0, result.output
    assert "warning" not in result.stderr


def test_reserve_rejects_ttl_below_minimum(stub: Stub) -> None:
    result = CliRunner().invoke(main, ["reserve", "1GiB", "--ttl", "0.0005", "--url", stub.url])
    assert result.exit_code == EXIT_INVALID
    assert "--ttl must be at least" in result.output
    assert stub.seen == []


def test_reserve_short_ttl_default_renewal_keeps_it_alive(stub: Stub) -> None:
    stub.routes[("POST", "/reservations")] = (
        201,
        {"reservation": _reservation(ttl_s=0.3), "evicted": []},
    )
    stub.routes[("POST", "/reservations/rsv-1/renew")] = (200, _reservation(ttl_s=0.3))
    stub.routes[("DELETE", "/reservations/rsv-1")] = (200, _reservation(ttl_s=0.3))
    result = CliRunner().invoke(
        main,
        ["reserve", "1GiB", "--ttl", "0.3", "--url", stub.url, "--",
         sys.executable, "-c", "import time; time.sleep(1.8)"],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    renewals = stub.calls().count(("POST", "/reservations/rsv-1/renew"))
    assert renewals >= 1.8 / 0.3  # every 0.15s, i.e. well within the TTL


# -- _Renewer --------------------------------------------------------------------------


class _FakeClient:
    def __init__(self, *errors: BaseException | None) -> None:
        self.errors = list(errors)
        self.calls = 0

    def call(self, *_: object) -> object:
        self.calls += 1
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        return {}


def _api_error(status: int, code: str) -> BaseException:
    from ballastd.client import ApiError, ApiResponse  # noqa: PLC0415

    return ApiError(ApiResponse(status, {"error": {"code": code, "message": code}}))


def _renewer(client: _FakeClient, **kw: Any) -> Any:
    from ballastd.cli import _Renewer  # noqa: PLC0415

    renewer = _Renewer(client, "/reservations/r/renew", "me", 0.01, "reserve", **kw)  # type: ignore[arg-type]
    lost = threading.Event()
    renewer.on_lost = lost.set
    return renewer, lost


@pytest.mark.parametrize(("status", "code"), [(401, "unauthorized"), (403, "forbidden")])
def test_renewer_auth_failure_is_fatal(status: int, code: str) -> None:
    client = _FakeClient(_api_error(status, code))
    renewer, lost = _renewer(client)
    renewer.start()
    assert lost.wait(2)
    renewer.join(2)
    assert renewer.lost == f"{code}: {code}"
    assert client.calls == 1  # no pointless retries with a rejected token


def test_renewer_gives_up_once_ttl_has_certainly_passed() -> None:
    from ballastd.client import DaemonUnreachable  # noqa: PLC0415

    now = [100.0]
    client = _FakeClient(None, *[DaemonUnreachable("down")] * 1000)

    def clock() -> float:
        now[0] += 0.5  # half a TTL per read
        return now[0]

    renewer, lost = _renewer(client, ttl_s=2.0, clock=clock)
    renewer.start()
    assert lost.wait(5)
    renewer.join(2)
    assert renewer.lost is not None
    assert renewer.lost.startswith("expired")
    assert 2 <= client.calls < 10


def test_renewer_transient_failures_within_ttl_are_retried() -> None:
    from ballastd.client import DaemonUnreachable  # noqa: PLC0415

    client = _FakeClient(DaemonUnreachable("blip"), _api_error(503, "unavailable"), None, None)
    renewer, lost = _renewer(client, ttl_s=60.0)
    renewer.start()
    deadline = time.monotonic() + 5
    while client.calls < 5 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert renewer.finish() is None
    renewer.join(2)
    assert not lost.is_set()


def test_renewer_survives_unexpected_exceptions(capsys: pytest.CaptureFixture[str]) -> None:
    client = _FakeClient(RuntimeError("boom"), ValueError("bad json"), None)
    renewer, lost = _renewer(client)
    renewer.start()
    deadline = time.monotonic() + 5
    while client.calls < 4 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert renewer.is_alive()  # the thread did not die
    assert renewer.finish() is None
    renewer.join(2)
    assert not lost.is_set()
    err = capsys.readouterr().err
    assert "renew failed unexpectedly: RuntimeError: boom" in err


# -- ballast mcp resolves like other clients -------------------------------------------


@posix_only
def test_mcp_uses_client_resolution(xdg: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ballastd import cli  # noqa: PLC0415
    from ballastd.mcp import transports  # noqa: PLC0415

    seen: list[tuple[str, str | None]] = []

    class Recorder:
        target = "recorded"

        def __init__(self, url: str, *, uds: str | None, token: str | None, timeout: float):
            seen.append((url, token))

    async def fake_stdio(server: object) -> None:
        return None

    monkeypatch.setattr(transports, "run_stdio", fake_stdio)
    monkeypatch.setattr(cli, "BallastClient", Recorder)
    monkeypatch.setattr("ballastd.mcp.backends.RemoteBackend", lambda client, _environ=None: client)
    _write(xdg / "ballastd.toml", '[api]\nhost = "::"\nport = 7999\n')
    _write(xdg / "ballastd.env", f"BALLASTD_MUTATE_TOKEN={SECRET}\nBALLASTD_READ_TOKEN={TOKEN_R}\n")

    assert CliRunner().invoke(main, ["mcp"], env={"MY": ""}).exit_code == 0
    assert (
        CliRunner().invoke(main, ["mcp", "--token-env", "MY"], env={"MY": "x" * 20}).exit_code == 0
    )
    assert CliRunner().invoke(main, ["mcp", "--url", "http://127.0.0.1:1"]).exit_code == 0
    assert seen == [
        ("http://[::1]:7999", SECRET),  # config endpoint + mutate token from the env file
        ("http://[::1]:7999", "x" * 20),  # --token-env wins
        ("http://127.0.0.1:1", None),  # explicit endpoint: no file token
    ]


# -- service uninstall --drain: system scope and JSON details ---------------------------


def test_uninstall_system_scope_drain_uses_system_config(
    xdg: Path, tmp_path: Path, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "linux" or os.name != "posix":
        pytest.skip("systemd flow")
    etc = tmp_path / "etc" / "ballastd"
    unit = tmp_path / "system" / "ballastd.service"
    unit.parent.mkdir(parents=True)
    files = {"config": etc / "ballastd.toml", "env_file": etc / "ballastd.env"}
    unit.write_text(render_systemd_unit(_spec(scope="system", **files)))
    real_paths = svc.service_paths

    def paths(platform: Any, scope: Any, **kw: Any) -> svc.ServicePaths:
        if scope == "system":
            return svc.ServicePaths(
                unit=unit, config=etc / "ballastd.toml", env_file=etc / "ballastd.env"
            )
        return real_paths(platform, scope, **kw)

    runner = _Runner()
    monkeypatch.setattr(svc, "service_paths", paths)
    monkeypatch.setattr(svc, "uninstall_preflight", lambda *a, **k: None)  # needs root
    monkeypatch.setattr(svc, "run_command", runner)
    # The user's own files point elsewhere with another token; they must be ignored.
    _write(xdg / "ballastd.toml", "[api]\nport = 1\n")
    _write(xdg / "ballastd.env", "BALLASTD_MUTATE_TOKEN=" + "u" * 24 + "\n")
    _write(etc / "ballastd.toml", f"[api]\nport = {stub.port}\n")
    _write(etc / "ballastd.env", f"BALLASTD_MUTATE_TOKEN={SECRET}\n")
    failure = {
        **DRAINED,
        "ok": False,
        "errors": [
            {"kind": "reservation", "id": "rsv-9", "workload_id": None,
             "code": "reservation_busy", "message": "still being admitted"},
        ],
    }  # fmt: skip
    _runs_the_service(stub)
    stub.routes[("POST", "/drain")] = (200, failure)

    result = CliRunner().invoke(
        main,
        ["service", "uninstall", "--scope", "system", "--platform", "systemd", "--drain",
         "--json"],
    )  # fmt: skip
    assert result.exit_code == EXIT_FAILED, result.output
    assert stub.seen == [ASKED, ("POST", "/drain", f"Bearer {SECRET}", CLOSE)]
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "drain_failed"
    assert error["details"]["drain"]["errors"][0]["id"] == "rsv-9"  # not hidden in JSON mode
    assert unit.exists()
    assert runner.calls == []
