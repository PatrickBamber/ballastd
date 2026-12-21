"""``ballast serve --env-file``: secure bearer-token files (and their launchd wiring).

Every file lives under ``tmp_path``; nothing is served (``create_app`` is
replaced by a probe that captures the auth config and stops startup), and the
service manager is always a recording fake.
"""

from __future__ import annotations

import os
import plistlib
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ballastd import cli, envfile
from ballastd import service as svc
from ballastd.api import server as api_server
from ballastd.api.auth import AuthConfig, Scope
from ballastd.envfile import (
    MAX_ENV_FILE_BYTES,
    TOKEN_ENV_DEFAULTS,
    EnvFileError,
    merge_environment,
    read_env_file,
)
from ballastd.errors import ConfigError
from ballastd.hostsetup import render_config
from ballastd.service import CommandResult, ServiceError, ServiceSpec
from tests.helpers import UMA

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file semantics")

READ = "read-token-0123456789abcdef"
MUTATE = "mutate-token-0123456789abcdef"
SECRET = "s3cret-value-that-must-never-leak-0123"  # noqa: S105 - test sentinel
EXE = Path("/opt/ballast/bin/ballast")
CONFIG = Path("/etc/ballastd/ballastd.toml")


def token_file(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


@pytest.fixture
def tokens(tmp_path: Path) -> Path:
    return token_file(
        tmp_path / "ballastd.env",
        f"# bearer tokens\n\nBALLASTD_READ_TOKEN={READ}\nexport BALLASTD_MUTATE_TOKEN='{MUTATE}'\n",
    )


@pytest.fixture(autouse=True)
def _clean_token_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*TOKEN_ENV_DEFAULTS, "MY_READ", "MY_MUTATE"):
        monkeypatch.delenv(name, raising=False)


# -- read_env_file: valid files --------------------------------------------------------


def test_reads_tokens_with_comments_blank_lines_export_and_quotes(tokens: Path) -> None:
    assert read_env_file(tokens, TOKEN_ENV_DEFAULTS) == {
        "BALLASTD_READ_TOKEN": READ,
        "BALLASTD_MUTATE_TOKEN": MUTATE,
    }


def test_reads_double_quotes_crlf_and_indented_comments(tmp_path: Path) -> None:
    path = token_file(
        tmp_path / "t.env", f'  # note\r\n\tBALLASTD_MUTATE_TOKEN="{MUTATE},{READ}"\r\n'
    )
    assert read_env_file(path, TOKEN_ENV_DEFAULTS) == {"BALLASTD_MUTATE_TOKEN": f"{MUTATE},{READ}"}


def test_empty_file_is_valid_and_yields_nothing(tmp_path: Path) -> None:
    assert read_env_file(token_file(tmp_path / "t.env", ""), TOKEN_ENV_DEFAULTS) == {}


def test_mode_0400_is_accepted(tmp_path: Path) -> None:
    path = token_file(tmp_path / "t.env", f"BALLASTD_READ_TOKEN={READ}\n", mode=0o400)
    assert read_env_file(path, TOKEN_ENV_DEFAULTS) == {"BALLASTD_READ_TOKEN": READ}


# -- read_env_file: file security ------------------------------------------------------


def _refused(path: Path, match: str, **kwargs: Any) -> EnvFileError:
    with pytest.raises(EnvFileError, match=match) as exc:
        read_env_file(path, TOKEN_ENV_DEFAULTS, **kwargs)
    assert SECRET not in str(exc.value)
    assert exc.value.code == "env_file_invalid"
    return exc.value


def test_missing_file_is_refused(tmp_path: Path) -> None:
    _refused(tmp_path / "absent.env", "does not exist")


def test_symlink_is_refused_even_to_a_secure_file(tmp_path: Path) -> None:
    target = token_file(tmp_path / "real.env", f"BALLASTD_READ_TOKEN={SECRET}\n")
    link = tmp_path / "link.env"
    link.symlink_to(target)
    _refused(link, "symbolic link")


def test_directory_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "dir.env"
    directory.mkdir(mode=0o700)
    _refused(directory, "not a regular file")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs mkfifo")
def test_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo.env"
    os.mkfifo(fifo, 0o600)  # no writer: a blocking open would hang forever
    _refused(fifo, "not a regular file")


def test_device_is_refused() -> None:
    _refused(Path(os.devnull), "not a regular file")


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620, 0o602, 0o610, 0o601, 0o644, 0o666])
def test_group_or_world_permissions_are_refused(tmp_path: Path, mode: int) -> None:
    path = token_file(tmp_path / "t.env", f"BALLASTD_READ_TOKEN={SECRET}\n", mode=mode)
    error = _refused(path, f"mode {mode:04o}")
    assert "chmod 600" in str(error)


def test_wrong_owner_is_refused(tokens: Path) -> None:
    other = os.geteuid() + 1
    error = _refused(tokens, "owned by uid", euid=other)
    assert f"uid {other}" in str(error)


def test_oversized_file_is_refused(tmp_path: Path) -> None:
    path = token_file(tmp_path / "t.env", "#" * (MAX_ENV_FILE_BYTES + 1))
    _refused(path, "larger than")


def test_file_growing_after_fstat_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = token_file(tmp_path / "t.env", "")
    real_read = os.read
    monkeypatch.setattr(os, "read", lambda fd, n: b"#" * n if n > 1 else real_read(fd, n))
    _refused(path, "larger than")


def test_unreadable_file_is_refused(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses file modes")
    path = token_file(tmp_path / "t.env", f"BALLASTD_READ_TOKEN={SECRET}\n", mode=0o200)
    _refused(path, "not readable")


def test_invalid_utf8_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "t.env"
    path.write_bytes(b"BALLASTD_READ_TOKEN=\xff\xfe" + SECRET.encode() + b"\n")
    path.chmod(0o600)
    _refused(path, "UTF-8")


# -- read_env_file: syntax -------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "match"),
    [
        (f"{SECRET}", "expected KEY=VALUE"),
        (f"=x{SECRET}", "expected KEY=VALUE"),
        (f"BALLASTD_READ_TOKEN ={SECRET}", "expected KEY=VALUE"),
        (f"1BAD={SECRET}", "expected KEY=VALUE"),
        (f"export{SECRET}=x", "expected KEY=VALUE"),
        (f"BALLASTD_READ_TOKEN= {SECRET}", "whitespace"),
        (f"BALLASTD_READ_TOKEN={SECRET} # trailing comment", "whitespace"),
        (f"BALLASTD_READ_TOKEN='{SECRET}\"", "quote"),
        (f'BALLASTD_READ_TOKEN="{SECRET}', "quote"),
        (f"BALLASTD_READ_TOKEN=a'{SECRET}'", "quote"),
        (f"BALLASTD_READ_TOKEN={SECRET}\\n", "'\\\\'"),
        (f"BALLASTD_READ_TOKEN=${{{SECRET}}}", r"'\$'"),
        (f"BALLASTD_READ_TOKEN=`{SECRET}`", "'`'"),
        (f"BALLASTD_READ_TOKEN={SECRET}\x01", "control"),
        ("BALLASTD_READ_TOKEN=", "empty value"),
        ("BALLASTD_READ_TOKEN=''", "empty value"),
    ],
)
def test_malformed_lines_are_refused(tmp_path: Path, line: str, match: str) -> None:
    path = token_file(tmp_path / "t.env", f"# ok\n{line}\n")
    error = _refused(path, match)
    assert "line 2" in str(error)


@pytest.mark.parametrize("key", ["PATH", "LD_PRELOAD", "BALLASTD_TOKEN", "BALLASTD_CONFIG"])
def test_unknown_keys_are_refused(tmp_path: Path, key: str) -> None:
    path = token_file(tmp_path / "t.env", f"{key}={SECRET}\n")
    error = _refused(path, "variable is not allowed")
    assert key not in str(error)  # never echoed (see the bare-token regression below)
    assert "BALLASTD_MUTATE_TOKEN, BALLASTD_READ_TOKEN" in str(error)


def test_custom_token_names_replace_the_defaults(tmp_path: Path) -> None:
    path = token_file(tmp_path / "t.env", f"MY_READ={READ}\n")
    assert read_env_file(path, {"MY_READ", "MY_MUTATE"}) == {"MY_READ": READ}
    default = token_file(tmp_path / "d.env", f"BALLASTD_READ_TOKEN={SECRET}\n")
    with pytest.raises(EnvFileError, match="not allowed") as exc:
        read_env_file(default, {"MY_READ", "MY_MUTATE"})
    assert SECRET not in str(exc.value)


def test_duplicate_keys_are_refused(tmp_path: Path) -> None:
    path = token_file(
        tmp_path / "t.env",
        f"BALLASTD_READ_TOKEN={READ}\n\nexport BALLASTD_READ_TOKEN={SECRET}\n",
    )
    error = _refused(path, "set more than once")
    assert "line 3" in str(error)
    assert "first on line 1" in str(error)
    assert READ not in str(error)


# -- precedence ------------------------------------------------------------------------


def test_merge_combines_disjoint_sources() -> None:
    merged = merge_environment(
        {"BALLASTD_READ_TOKEN": READ, "HOME": "/h"}, {"BALLASTD_MUTATE_TOKEN": MUTATE}
    )
    assert merged == {"BALLASTD_READ_TOKEN": READ, "BALLASTD_MUTATE_TOKEN": MUTATE, "HOME": "/h"}


def test_merge_refuses_a_variable_set_in_both() -> None:
    with pytest.raises(EnvFileError, match="BALLASTD_MUTATE_TOKEN set both") as exc:
        merge_environment({"BALLASTD_MUTATE_TOKEN": READ}, {"BALLASTD_MUTATE_TOKEN": SECRET})
    assert SECRET not in str(exc.value)
    assert READ not in str(exc.value)


def test_merge_treats_an_empty_environment_variable_as_unset() -> None:
    merged = merge_environment({"BALLASTD_MUTATE_TOKEN": ""}, {"BALLASTD_MUTATE_TOKEN": MUTATE})
    assert merged["BALLASTD_MUTATE_TOKEN"] == MUTATE


# -- ballast serve --env-file ----------------------------------------------------------


class _Started(ConfigError):
    code = "probe_reached"


@pytest.fixture
def fake_config(tmp_path: Path) -> Path:
    config = tmp_path / "ballastd.toml"
    config.write_text(render_config(UMA, state_dir=str(tmp_path / "state"), driver="fake"))
    return config


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> list[AuthConfig]:
    """Replace ``create_app``: record the auth config, then stop before serving."""
    seen: list[AuthConfig] = []

    def probe(settings: Any) -> Any:
        seen.append(settings.auth)
        raise _Started("startup reached")

    monkeypatch.setattr(api_server, "create_app", probe)
    return seen


def serve(config: Path, *args: str, env: dict[str, str] | None = None) -> Any:
    return CliRunner().invoke(
        cli.main, ["serve", "--config", str(config), "--fake", "--port", "0", *args], env=env
    )


def test_serve_loads_tokens_from_env_file_and_binds_non_loopback(
    fake_config: Path, tokens: Path, captured: list[AuthConfig]
) -> None:
    before = dict(os.environ)
    result = serve(fake_config, "--host", "0.0.0.0", "--env-file", str(tokens))
    assert "startup reached" in result.output, result.output
    (auth,) = captured
    assert auth.scopes_for(READ) == frozenset({Scope.READ})
    assert auth.scopes_for(MUTATE) == frozenset({Scope.READ, Scope.MUTATE})
    assert dict(os.environ) == before  # never exported: workloads cannot inherit them
    assert READ not in result.output
    assert MUTATE not in result.output


def test_serve_without_env_file_refuses_non_loopback(
    fake_config: Path, captured: list[AuthConfig]
) -> None:
    result = serve(fake_config, "--host", "0.0.0.0")
    assert result.exit_code == cli.EXIT_INVALID
    assert "without bearer-token auth" in result.output
    assert captured == []


def test_serve_env_file_honours_custom_token_names(
    fake_config: Path, tmp_path: Path, captured: list[AuthConfig]
) -> None:
    path = token_file(tmp_path / "t.env", f"MY_MUTATE={MUTATE}\n")
    names = ["--read-token-env", "MY_READ", "--mutate-token-env", "MY_MUTATE"]
    result = serve(fake_config, *names, "--env-file", str(path))
    assert "startup reached" in result.output, result.output
    assert captured[0].scopes_for(MUTATE) == frozenset({Scope.READ, Scope.MUTATE})
    refused = serve(fake_config, *names, "--env-file", str(token_file(
        tmp_path / "d.env", f"BALLASTD_MUTATE_TOKEN={SECRET}\n")))  # fmt: skip
    assert refused.exit_code == cli.EXIT_INVALID
    assert "not allowed" in refused.output
    assert SECRET not in refused.output


def test_serve_combines_env_file_with_disjoint_environment(
    fake_config: Path, tmp_path: Path, captured: list[AuthConfig]
) -> None:
    path = token_file(tmp_path / "t.env", f"BALLASTD_MUTATE_TOKEN={MUTATE}\n")
    result = serve(fake_config, "--env-file", str(path), env={"BALLASTD_READ_TOKEN": READ})
    assert "startup reached" in result.output, result.output
    assert captured[0].scopes_for(READ) == frozenset({Scope.READ})
    assert captured[0].scopes_for(MUTATE) == frozenset({Scope.READ, Scope.MUTATE})


def test_serve_refuses_a_token_set_in_environment_and_env_file(
    fake_config: Path, tmp_path: Path, captured: list[AuthConfig]
) -> None:
    path = token_file(tmp_path / "t.env", f"BALLASTD_MUTATE_TOKEN={SECRET}\n")
    result = serve(fake_config, "--env-file", str(path), env={"BALLASTD_MUTATE_TOKEN": MUTATE})
    assert result.exit_code == cli.EXIT_INVALID
    assert result.stderr.startswith("env_file_invalid: ")
    assert "set both" in result.output
    assert SECRET not in result.output
    assert MUTATE not in result.output
    assert captured == []


@pytest.mark.parametrize(
    ("setup", "match"),
    [
        ("missing", "does not exist"),
        ("symlink", "symbolic link"),
        ("world", "mode 0644"),
        ("malformed", "expected KEY=VALUE"),
        ("unknown", "is not allowed"),
        ("short", "at least 16"),
    ],
)
def test_serve_env_file_failures_exit_2_without_leaking(
    fake_config: Path, tmp_path: Path, captured: list[AuthConfig], setup: str, match: str
) -> None:
    path = tmp_path / "t.env"
    good = f"BALLASTD_READ_TOKEN={SECRET}\n"
    if setup == "symlink":
        path.symlink_to(token_file(tmp_path / "real.env", good))
    elif setup == "world":
        token_file(path, good, mode=0o644)
    elif setup == "malformed":
        token_file(path, f"{SECRET}\n")
    elif setup == "unknown":
        token_file(path, f"OTHER_SECRET={SECRET}\n")
    elif setup == "short":
        token_file(path, "BALLASTD_READ_TOKEN=tooshort\n")
    result = serve(fake_config, "--env-file", str(path))
    assert result.exit_code == cli.EXIT_INVALID, result.output
    assert match in result.output
    assert SECRET not in result.output
    assert "tooshort" not in result.output
    assert captured == []


def test_serve_env_file_wrong_owner(
    fake_config: Path, tokens: Path, captured: list[AuthConfig], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    result = serve(fake_config, "--env-file", str(tokens))
    assert result.exit_code == cli.EXIT_INVALID
    assert "owned by uid" in result.output
    assert captured == []


def test_serve_env_file_on_windows_is_platform_unsupported(
    fake_config: Path, tokens: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    result = serve(fake_config, "--env-file", str(tokens))
    assert result.exit_code == cli.EXIT_INVALID
    assert result.stderr.startswith("platform_unsupported: ")


def test_read_env_file_off_posix_is_platform_unsupported(
    tokens: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ballastd.errors import PlatformUnsupportedError  # noqa: PLC0415

    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(PlatformUnsupportedError):
        read_env_file(tokens, TOKEN_ENV_DEFAULTS)


def test_serve_on_macos_fake_driver_reads_env_file(
    fake_config: Path, tokens: Path, captured: list[AuthConfig], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    result = serve(fake_config, "--host", "0.0.0.0", "--env-file", str(tokens))
    assert "startup reached" in result.output, result.output
    assert captured[0].enabled


def test_serve_help_documents_env_file() -> None:
    text = CliRunner().invoke(cli.main, ["serve", "--help"]).output
    assert "--env-file" in text
    assert "mode 0600" in text
    assert "no precedence" in text


# -- launchd: --env-file in ProgramArguments -------------------------------------------


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> CommandResult:
        self.calls.append(list(argv))
        return CommandResult(3 if "bootout" in argv else 0)


def launchd_spec(env_file: Path | None, **kwargs: Any) -> ServiceSpec:
    return ServiceSpec("launchd", "user", EXE, CONFIG, env_file=env_file, **kwargs)


def test_launchd_spec_passes_env_file_to_serve() -> None:
    spec = launchd_spec(Path("/etc/ballastd/tokens.env"), host="0.0.0.0", port=7)
    assert spec.argv() == (
        str(EXE), "serve", "--config", str(CONFIG), "--host", "0.0.0.0", "--port", "7",
        "--env-file", "/etc/ballastd/tokens.env",
    )  # fmt: skip
    assert "--env-file" not in launchd_spec(None).argv()


def test_systemd_keeps_environment_file_and_not_serve_flag() -> None:
    spec = ServiceSpec("systemd", "user", EXE, CONFIG, env_file=Path("/etc/ballastd/x.env"))
    assert "--env-file" not in spec.argv()
    assert "EnvironmentFile=-/etc/ballastd/x.env" in svc.render_systemd_unit(spec)


def test_launchd_install_with_env_file_never_embeds_secrets(tmp_path: Path, tokens: Path) -> None:
    plist = tmp_path / "LaunchAgents/dev.ballastd.daemon.plist"
    runner = FakeRunner()
    report = svc.install(
        launchd_spec(tokens, log_dir=tmp_path / "logs"),
        plist,
        runner=runner,
        euid=os.geteuid(),
        uid=501,
        system="darwin",
    )
    data = plist.read_bytes()
    loaded = plistlib.loads(data)
    assert loaded["ProgramArguments"][-2:] == ["--env-file", str(tokens)]
    assert READ.encode() not in data
    assert MUTATE.encode() not in data
    assert not any("TOKEN" in key for key in loaded["EnvironmentVariables"])
    assert any(str(tokens) in n and "0600" in n for n in report.notes)
    assert ["launchctl", "bootstrap", "gui/501", str(plist)] in runner.calls


@pytest.mark.parametrize(("mode", "match"), [(0o644, "mode 0644"), (None, "does not exist")])
def test_launchd_install_refuses_an_env_file_serve_would_refuse(
    tmp_path: Path, mode: int | None, match: str
) -> None:
    path = tmp_path / "t.env"
    if mode is not None:
        token_file(path, f"BALLASTD_MUTATE_TOKEN={SECRET}\n", mode=mode)
    plist = tmp_path / "dev.ballastd.daemon.plist"
    runner = FakeRunner()
    with pytest.raises(ServiceError, match=match) as exc:
        svc.install(
            launchd_spec(path), plist, runner=runner, euid=os.geteuid(), uid=501, system="darwin"
        )
    assert exc.value.invalid
    assert SECRET not in str(exc.value)
    assert not plist.exists()
    assert runner.calls == []


def test_launchd_install_checks_owner_against_the_daemon_user(tmp_path: Path, tokens: Path) -> None:
    with pytest.raises(ServiceError, match="owned by uid"):
        svc.install(
            launchd_spec(tokens),
            tmp_path / "p.plist",
            runner=FakeRunner(),
            euid=os.geteuid() + 1,
            uid=501,
            system="darwin",
        )


def test_launchd_dry_run_does_not_need_the_env_file(tmp_path: Path) -> None:
    missing = tmp_path / "not-yet.env"
    report = svc.install(
        launchd_spec(missing), tmp_path / "p.plist", dry_run=True, euid=501, uid=501
    )
    assert not report.written
    assert any(str(missing) in n for n in report.notes)


# -- CLI on a (simulated) macOS host ---------------------------------------------------


@pytest.fixture
def mac_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".config/ballastd").mkdir(parents=True)
    (home / ".config/ballastd/ballastd.toml").write_text(
        render_config(UMA, state_dir="state", driver="fake")
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("BALLASTD_CONFIG", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    return home


def test_cli_service_print_launchd_with_env_file(mac_home: Path, tokens: Path) -> None:
    result = CliRunner().invoke(
        cli.main, ["service", "print", "--executable", str(EXE), "--env-file", str(tokens)]
    )
    assert result.exit_code == 0, result.output
    loaded = plistlib.loads(result.output.encode())
    assert loaded["ProgramArguments"][-2:] == ["--env-file", str(tokens)]
    assert READ not in result.output
    assert MUTATE not in result.output
    plain = CliRunner().invoke(cli.main, ["service", "print", "--executable", str(EXE)])
    assert "--env-file" not in plistlib.loads(plain.output.encode())["ProgramArguments"]


def test_cli_service_install_launchd_with_env_file(
    mac_home: Path, tokens: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    monkeypatch.setattr(svc, "run_command", runner)
    monkeypatch.setattr(os, "getuid", lambda: 501)
    args = ["service", "install", "--executable", str(EXE), "--env-file", str(tokens), "--json"]
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == 0, result.output
    plist = mac_home / "Library/LaunchAgents/dev.ballastd.daemon.plist"
    data = plist.read_bytes()
    assert plistlib.loads(data)["ProgramArguments"][-2:] == ["--env-file", str(tokens)]
    assert READ.encode() not in data
    assert MUTATE.encode() not in data
    assert READ not in result.output
    tokens.chmod(0o640)
    refused = CliRunner().invoke(cli.main, args)
    assert refused.exit_code == cli.EXIT_INVALID
    assert "chmod 600" in refused.output
    assert READ not in refused.output
    assert stat.S_IMODE(tokens.stat().st_mode) == 0o640  # never "fixed" behind the user's back


# -- regression: interrogate review of the --env-file implementation -------------------

BARE_BASE32 = "MZXW6YTBOI5W243FMV2GK3TUN5ZGK==="  # padded: splits on "=" into a valid "KEY"
BARE_BASE64 = "c2VjcmV0X3Rva2VuX3ZhbHVlXzAxMjM0NQ=="


@pytest.mark.parametrize("bare", [BARE_BASE32, BARE_BASE64])
def test_bare_padded_token_line_is_never_echoed(tmp_path: Path, bare: str) -> None:
    """P1-1: a token pasted without ``KEY=`` parses as an unknown key; never print it."""
    path = token_file(tmp_path / "t.env", f"BALLASTD_READ_TOKEN={READ}\n{bare}\n")
    with pytest.raises(EnvFileError, match="line 2: variable is not allowed") as exc:
        read_env_file(path, TOKEN_ENV_DEFAULTS)
    stem = bare.rstrip("=")
    assert stem not in str(exc.value)
    assert stem[:8] not in str(exc.value)


def test_bare_padded_token_is_not_echoed_by_serve(
    fake_config: Path, tmp_path: Path, captured: list[AuthConfig]
) -> None:
    path = token_file(tmp_path / "t.env", f"{BARE_BASE32}\n")
    result = serve(fake_config, "--env-file", str(path))
    assert result.exit_code == cli.EXIT_INVALID
    assert BARE_BASE32.rstrip("=") not in result.output
    assert captured == []


class _BrokenOs:
    """``os`` for ``ballastd.envfile`` only, with one call failing like a dying disk."""

    def __init__(self, broken: str) -> None:
        self.broken = broken

    def __getattr__(self, name: str) -> Any:
        if name == self.broken:

            def fail(*args: Any) -> Any:
                raise OSError(5, "Input/output error")

            return fail
        return getattr(os, name)


@pytest.mark.parametrize("call", ["fstat", "read"])
def test_fstat_and_read_errors_fail_closed(
    tokens: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """P1-3: an OSError after open (e.g. EIO) is an EnvFileError, never a traceback."""
    monkeypatch.setattr(envfile, "os", _BrokenOs(call))
    with pytest.raises(EnvFileError, match=r"cannot be read \(Input/output error\)"):
        read_env_file(tokens, TOKEN_ENV_DEFAULTS)


@pytest.mark.parametrize("call", ["fstat", "read"])
def test_serve_read_error_exits_2(
    fake_config: Path,
    tokens: Path,
    captured: list[AuthConfig],
    monkeypatch: pytest.MonkeyPatch,
    call: str,
) -> None:
    monkeypatch.setattr(envfile, "os", _BrokenOs(call))
    result = serve(fake_config, "--env-file", str(tokens))
    assert result.exit_code == cli.EXIT_INVALID
    assert result.stderr.startswith("env_file_invalid: ")
    assert isinstance(result.exception, SystemExit)
    assert captured == []


def test_serve_env_file_directory_and_symlink_to_directory(
    fake_config: Path, tmp_path: Path, captured: list[AuthConfig]
) -> None:
    """P1-4: no Click pre-stat; both reach envfile and fail uniformly."""
    directory = tmp_path / "tokens.d"
    directory.mkdir(mode=0o700)
    link = tmp_path / "link.d"
    link.symlink_to(directory)
    plain = serve(fake_config, "--env-file", str(directory))
    assert plain.exit_code == cli.EXIT_INVALID
    assert plain.stderr.startswith("env_file_invalid: ")
    assert "not a regular file" in plain.stderr
    linked = serve(fake_config, "--env-file", str(link))
    assert linked.exit_code == cli.EXIT_INVALID
    assert linked.stderr.startswith("env_file_invalid: ")
    assert "symbolic link" in linked.stderr
    assert captured == []


def _install(path: Path, tmp_path: Path, **kwargs: Any) -> Any:
    return svc.install(
        launchd_spec(path, **kwargs),
        tmp_path / "p.plist",
        runner=FakeRunner(),
        euid=os.geteuid(),
        uid=501,
        system="darwin",
    )


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("BALLASTD_MUTATE_TOKEN=tooshort\n", "at least 16"),
        (f"BALLASTD_MUTATE_TOKEN={MUTATE},\n", "empty token"),
        (f"BALLASTD_READ_TOKEN={READ},,{MUTATE}\n", "empty token"),
        ("BALLASTD_READ_TOKEN=tok\u00a0en-0123456789abcdef\n", "printable|whitespace"),
    ],
)
def test_launchd_install_validates_token_values(tmp_path: Path, text: str, match: str) -> None:
    """P1-2: tokens ``serve`` would reject are rejected before the plist is written."""
    path = token_file(tmp_path / "t.env", text)
    with pytest.raises(ServiceError, match=match) as exc:
        _install(path, tmp_path)
    assert exc.value.invalid
    assert "tooshort" not in str(exc.value)
    assert not (tmp_path / "p.plist").exists()


def test_launchd_install_refuses_non_loopback_without_tokens(tmp_path: Path) -> None:
    """P1-2: an empty/comment-only file or no --env-file cannot back a LAN bind."""
    empty = token_file(tmp_path / "t.env", "# tokens go here\n")
    for env_file in (empty, None):
        runner = FakeRunner()
        with pytest.raises(ServiceError, match="without bearer-token auth") as exc:
            svc.install(
                launchd_spec(env_file),
                tmp_path / "p.plist",
                runner=runner,
                euid=os.geteuid(),
                uid=501,
                system="darwin",
                bind_host="0.0.0.0",
            )
        assert exc.value.invalid
        assert runner.calls == []
        assert not (tmp_path / "p.plist").exists()
    with pytest.raises(ServiceError, match="pass --env-file"):
        _install(None, tmp_path, host="0.0.0.0")  # type: ignore[arg-type]
    # Loopback without tokens and LAN with tokens are both fine.
    _install(empty, tmp_path)
    good = token_file(tmp_path / "good.env", f"BALLASTD_MUTATE_TOKEN={MUTATE}\n")
    _install(good, tmp_path, host="0.0.0.0")


def test_cli_launchd_install_checks_bind_from_config(
    mac_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-2: the config's ``api.host`` counts when --host is not given."""
    runner = FakeRunner()
    monkeypatch.setattr(svc, "run_command", runner)
    monkeypatch.setattr(os, "getuid", lambda: 501)
    config = mac_home / ".config/ballastd/ballastd.toml"
    config.write_text(config.read_text().replace('host = "127.0.0.1"', 'host = "0.0.0.0"'))
    plist = mac_home / "Library/LaunchAgents/dev.ballastd.daemon.plist"
    bare = CliRunner().invoke(cli.main, ["service", "install", "--executable", str(EXE)])
    assert bare.exit_code == cli.EXIT_INVALID, bare.output
    assert "without bearer-token auth" in bare.output
    assert not plist.exists()
    short = token_file(tmp_path / "short.env", "BALLASTD_MUTATE_TOKEN=tooshort\n")
    weak = CliRunner().invoke(
        cli.main, ["service", "install", "--executable", str(EXE), "--env-file", str(short)]
    )
    assert weak.exit_code == cli.EXIT_INVALID
    assert "at least 16" in weak.output
    assert "tooshort" not in weak.output
    good = token_file(tmp_path / "good.env", f"BALLASTD_MUTATE_TOKEN={MUTATE}\n")
    ok = CliRunner().invoke(
        cli.main, ["service", "install", "--executable", str(EXE), "--env-file", str(good)]
    )
    assert ok.exit_code == 0, ok.output
    assert plist.exists()
    assert runner.calls
    dry = CliRunner().invoke(
        cli.main, ["service", "install", "--executable", str(EXE), "--dry-run"]
    )
    assert dry.exit_code == 0, dry.output  # --dry-run checks nothing on the host


@pytest.mark.parametrize("bad", ["", ".", "..", "../t.env", "/etc/./t.env", "/etc/../t.env",
                                 "a/../t.env"])  # fmt: skip
def test_service_env_file_rejects_dot_components(mac_home: Path, bad: str) -> None:
    """P2-1: lexical check, no ``.resolve()`` (which would follow symlinks)."""
    result = CliRunner().invoke(
        cli.main, ["service", "print", "--executable", str(EXE), "--env-file", bad]
    )
    assert result.exit_code == cli.EXIT_INVALID, result.output
    assert "'.' or '..'" in result.output


def test_service_spec_rejects_dot_dot_env_file() -> None:
    with pytest.raises(ServiceError, match=r"'\.' or '\.\.'") as exc:
        launchd_spec(Path("/etc/ballastd/../tokens.env"))
    assert exc.value.invalid
    assert svc.has_dot_components("/a/./b")
    assert not svc.has_dot_components("/a/..b/.env")
