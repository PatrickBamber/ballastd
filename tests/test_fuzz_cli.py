"""Property-based and fuzz tests of the argument validation of ``ballast`` and ``bcoord``.

Nothing here reaches a daemon or starts a program: every connection is refused, the
functions that would serve or spawn fail the test, and home, configuration and state
are temporary directories.
"""

from __future__ import annotations

import io
import json
import os
import socket
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import NoReturn

import pytest
from click.testing import CliRunner, Result
from hypothesis import given, settings
from hypothesis import strategies as st

from ballastd.cli import main, parse_size
from tests._coord_loader import load_coord_module

bcoord_cli = load_coord_module("cli")
bcoord_config = load_coord_module("config")
bcoord_host = load_coord_module("host")
bcoord_runner = load_coord_module("runner")
bcoord_supervisor = load_coord_module("supervisor")
bcoord_settings = load_coord_module("settings")

FUZZ = settings(max_examples=int(os.environ.get("BALLASTD_FUZZ_EXAMPLES", "50")), deadline=None)

EXIT_CODES = {0, 1, 2, 3, 4, 5, 6, 7, 127}

_CLEARED = (
    "BALLAST_UDS",
    "BALLAST_TOKEN",
    "BALLASTD_TOKEN",
    "BALLASTD_READ_TOKEN",
    "BALLASTD_MUTATE_TOKEN",
    "BALLASTD_CONFIG",
    "BALLAST_OWNER_THREAD",
    "BALLAST_OWNER_RUN",
    "BALLAST_OWNER_JOB",
    "T3CODE_THREAD_ID",
    "BCOORD_JOB",
    "BCOORD_COMMAND_PID",
)


def _forbidden(*_: object, **__: object) -> NoReturn:
    raise AssertionError("a fuzzed command line reached a server, a service or a program")


def _refused(
    address: object, timeout: float | None = None, *_: object, **__: object
) -> socket.socket:
    """Takes the timeout as a real connection would, then refuses."""
    with socket.socket() as probe:
        probe.settimeout(timeout)
    raise ConnectionRefusedError("refused by the test")


def _refused_unix(_: object) -> NoReturn:
    raise ConnectionRefusedError("refused by the test")


@pytest.fixture(scope="module", autouse=True)
def isolated(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    root = tmp_path_factory.mktemp("fuzz-cli")
    with pytest.MonkeyPatch.context() as mp:
        for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
            mp.setenv(name, str(root / "home"))
        mp.setenv("XDG_CONFIG_HOME", str(root / "config"))
        mp.setenv("XDG_STATE_HOME", str(root / "state"))
        mp.setenv("BALLAST_URL", "http://127.0.0.1:1")
        mp.setenv("BALLAST_SCOPE", "0")
        for name in _CLEARED:
            mp.delenv(name, raising=False)
        mp.chdir(root)
        mp.setattr(socket, "create_connection", _refused)
        mp.setattr("ballastd.client._UnixConnection.connect", _refused_unix)
        for target in (
            "ballastd.api.server.serve",
            "ballastd.winloop.run_app",
            "ballastd.mcp.transports.run_stdio",
            "ballastd.supervisor.supervise",
            "ballastd.service.run_command",
        ):
            mp.setattr(target, _forbidden)
        mp.setattr("ballastd.cli.scope_prefix", lambda _: None)
        mp.setattr(bcoord_runner, "execute", _forbidden)
        mp.setattr(bcoord_supervisor, "submit", _forbidden)
        mp.setattr(bcoord_host.Ballast, "status", lambda _: None)
        yield root


def invoke(args: list[str]) -> Result:
    result = CliRunner().invoke(main, args)
    assert result.exception is None or isinstance(result.exception, SystemExit), (
        args,
        result.exception,
    )
    assert result.exit_code in EXIT_CODES, (args, result.exit_code, result.output)
    return result


def refused_as_invalid(args: list[str]) -> Result:
    """Exit 2, and stdout is empty (a usage error of Click) or the JSON error envelope."""
    result = invoke(args)
    assert result.exit_code == 2, (args, result.output)
    if "--json" in args and result.stdout:
        error = json.loads(result.stdout)["error"]
        assert error["code"]
        assert error["message"]
    return result


def bcoord(argv: list[str]) -> int:
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="backslashreplace")
    err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="backslashreplace")
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = bcoord_cli.main(argv)
        except SystemExit as exc:
            code = exc.code
    assert isinstance(code, int), (argv, code)
    return code


def _parses(kind: type[int] | type[float], text: str) -> bool:
    try:
        kind(text)
    except ValueError:
        return False
    return True


characters = st.characters(exclude_categories=["Cs"], exclude_characters="\0")
text = st.text(characters, max_size=12)
not_int = text.filter(lambda t: not _parses(int, t))
not_float = text.filter(lambda t: not _parses(float, t))
bad_port = st.one_of(
    st.integers(max_value=-1).map(str), st.integers(min_value=65536).map(str), not_int
)
bad_port_or_zero = st.one_of(bad_port, st.just("0"))
negative = st.floats(max_value=0, exclude_max=True, allow_nan=False).map(str)
bad_interval = st.one_of(negative, st.sampled_from(["0", "-0", "nan", "inf", "-inf"]), not_float)
bad_wait = st.one_of(
    negative,
    st.floats(min_value=60, exclude_min=True, allow_nan=False).map(str),
    not_float,
)
filename = st.text("abcdefgh0123456789_-", min_size=1, max_size=12).map(lambda t: f"p-{t}")
as_json = st.sampled_from([[], ["--json"]])

_NEVER_FIRST = {"serve", "demo", "tray", "mcp", "service", "supervise", "init", "link"}
_DEVICES = {"con", "conin$", "conout$", "prn", "aux", "nul"}
_WORDS = (
    "status",
    "plan",
    "run",
    "reserve",
    "reservations",
    "drain",
    "lease",
    "acquire",
    "renew",
    "release",
    "list",
    "optimise",
    "auto",
    "advanced",
    "ownership",
    "show",
    "set",
    "reset",
    "mode",
    "config",
    "state",
    "check",
    "doctor",
    "--json",
    "--yes",
    "--dry-run",
    "--all",
    "--ttl",
    "--idle-ttl",
    "--wait",
    "--pool",
    "--owner",
    "--pid",
    "--url",
    "--token",
    "--help",
    "--",
    "1GiB",
    "never",
    "a=b",
    "=",
)


def _harmless(token: str) -> bool:
    return not token.startswith(("//", "\\\\")) and token.lower().split(".")[0] not in _DEVICES


argv = st.lists(st.one_of(st.sampled_from(_WORDS), text.filter(_harmless)), max_size=8)


@FUZZ
@given(argv.filter(lambda a: not a or a[0] not in _NEVER_FIRST))
def test_any_argument_vector_ends_in_a_controlled_way(args: list[str]) -> None:
    invoke(args)


@FUZZ
@given(
    st.sampled_from(
        [
            ["status"],
            ["plan"],
            ["run"],
            ["reserve"],
            ["reservations"],
            ["drain"],
            ["lease", "acquire"],
            ["lease", "renew"],
            ["lease", "release"],
            ["lease", "list"],
            ["optimise"],
            ["auto", "show"],
            ["auto", "set"],
            ["auto", "reset"],
            ["auto", "mode"],
            ["advanced", "show"],
            ["advanced", "set"],
            ["advanced", "reset"],
            ["ownership", "show"],
            ["ownership", "set"],
            ["ownership", "reset"],
            ["config", "check"],
            ["state", "check"],
            ["doctor"],
        ]
    ),
    argv,
)
def test_any_arguments_of_a_subcommand(command: list[str], rest: list[str]) -> None:
    invoke(command + rest)


@FUZZ
@given(
    st.sampled_from(
        [["serve", "--config", "c"], ["mcp"], ["service", "install"], ["service", "print"]]
    ),
    bad_port,
)
def test_port_out_of_range_is_refused(command: list[str], port: str) -> None:
    result = refused_as_invalid([*command, f"--port={port}"])
    assert "--port" in result.stderr


@FUZZ
@given(bad_port_or_zero)
def test_demo_port_is_refused(port: str) -> None:
    result = refused_as_invalid(["demo", f"--port={port}"])
    assert "--port" in result.stderr


@FUZZ
@given(bad_port_or_zero, st.sampled_from(["listen", "connect"]))
def test_link_port_is_refused(isolated: Path, port: str, deed: str) -> None:
    extra = ["--name", "n", "--fingerprint", "0" * 64] if deed == "connect" else []
    directory = str(isolated / "links")
    refused_as_invalid(["link", "--directory", directory, deed, *extra, "--", "host", port])


@FUZZ
@given(
    st.sampled_from(["approve", "revoke", "disconnect", "unlink", "share-back"]),
    text.filter(lambda t: len(t) != 64),
)
def test_link_fingerprint_is_refused(isolated: Path, deed: str, fingerprint: str) -> None:
    refused_as_invalid(["link", "--directory", str(isolated / "links"), deed, "--", fingerprint])


@FUZZ
@given(
    st.sampled_from(["serve", "mcp"]),
    st.sampled_from(["--nope", "--log-level=loud", "--transport=pigeon", "--port=x"]),
    argv,
)
def test_a_server_never_starts_with_a_bad_option(command: str, bad: str, rest: list[str]) -> None:
    result = invoke([command, bad, *rest])
    assert result.exit_code == 2 or "--help" in rest


@FUZZ
@given(
    st.sampled_from(["install", "uninstall", "start", "stop", "status", "print"]),
    st.sampled_from(["--scope", "--platform"]),
    text.filter(
        lambda t: t not in {"user", "system", "auto", "systemd", "launchd", "taskscheduler"}
    ),
)
def test_service_choice_is_refused(deed: str, option: str, value: str) -> None:
    refused_as_invalid(["service", deed, f"{option}={value}"])


@FUZZ
@given(text.filter(_harmless), as_json)
def test_init_with_any_state_directory(state_dir: str, flag: list[str]) -> None:
    result = invoke(["init", f"--state-dir={state_dir}", *flag])
    assert result.exit_code in {0, 1, 2}


@FUZZ
@given(text.filter(lambda t: t not in {"process", "demo", "fake"}))
def test_init_driver_is_refused(driver: str) -> None:
    refused_as_invalid(["init", f"--driver={driver}"])


@FUZZ
@given(st.one_of(st.text(characters, max_size=40), filename))
def test_mcp_config_with_any_name(name: str) -> None:
    invoke(["mcp", "config", f"--name={name}", "--json"])


@FUZZ
@given(
    st.sampled_from([["config", "check"], ["state", "check"], ["status", "--state"]]),
    filename,
    st.binary(max_size=200),
    as_json,
)
def test_a_damaged_file_is_refused(
    isolated: Path, command: list[str], name: str, content: bytes, flag: list[str]
) -> None:
    path = isolated / name
    path.write_bytes(content)
    result = invoke([*command, str(path), *flag])
    assert result.exit_code in {0, 2}


@FUZZ
@given(
    st.sampled_from(
        [
            ["status"],
            ["reservations"],
            ["drain"],
            ["plan", "w"],
            ["lease", "list"],
            ["auto", "show"],
        ]
    ),
    bad_interval,
    as_json,
)
def test_timeout_is_refused(command: list[str], timeout: str, flag: list[str]) -> None:
    refused_as_invalid([*command, *flag, f"--timeout={timeout}"])


@FUZZ
@given(
    st.sampled_from(
        [
            (["run", "w"], "--ttl"),
            (["run", "w"], "--idle-ttl"),
            (["run", "w"], "--renew-every"),
            (["reserve", "1GiB"], "--ttl"),
            (["reserve", "1GiB"], "--renew-every"),
            (["lease", "acquire", "w"], "--ttl"),
            (["lease", "acquire", "w"], "--idle-ttl"),
        ]
    ),
    bad_interval.filter(lambda t: t != "never"),
    as_json,
)
def test_interval_is_refused(where: tuple[list[str], str], value: str, flag: list[str]) -> None:
    command, option = where
    refused_as_invalid([*command, *flag, f"{option}={value}"])


@FUZZ
@given(bad_wait, as_json)
def test_wait_is_refused(value: str, flag: list[str]) -> None:
    refused_as_invalid(["reserve", "1GiB", *flag, f"--wait={value}"])


def _no_size(value: str) -> bool:
    try:
        parse_size(value)
    except ValueError:
        return True
    return False


@FUZZ
@given(st.one_of(text, st.sampled_from(["0", "-1GiB", "1.5.5G", "9" * 40])).filter(_no_size))
def test_size_is_refused(size: str) -> None:
    refused_as_invalid(["reserve", "--json", "--", size])


bad_url = st.one_of(
    st.sampled_from(["", "127.0.0.1:1", "http://", "http://[::1", "http://127.0.0.1:x"]),
    st.sampled_from(["ftp", "file", "ws", "unix"]).map(lambda s: f"{s}://127.0.0.1:1"),
    st.integers(min_value=65536).map(lambda p: f"http://127.0.0.1:{p}"),
)


@FUZZ
@given(st.sampled_from([["status"], ["plan", "w"], ["reservations"]]), bad_url, as_json)
def test_url_is_refused(command: list[str], url: str, flag: list[str]) -> None:
    refused_as_invalid([*command, *flag, f"--url={url}"])


@FUZZ
@given(st.sampled_from(["\r", "\n", "\x01", "\x7f", "\u0100", "\r\n"]), as_json)
def test_token_that_no_header_carries_is_refused(bad: str, flag: list[str]) -> None:
    refused_as_invalid(["status", *flag, f"--token=abcdefgh{bad}ijklmnop"])


@FUZZ
@given(
    st.sampled_from(["auto", "advanced", "ownership"]),
    st.from_regex(r"x[a-z_]{0,10}", fullmatch=True),
    text,
    as_json,
)
def test_unknown_setting_is_refused(group: str, name: str, value: str, flag: list[str]) -> None:
    refused_as_invalid([group, "set", *flag, "--", f"{name}={value}"])


@FUZZ
@given(text.filter(lambda t: "=" not in t), as_json)
def test_ownership_setting_without_a_value_is_refused(change: str, flag: list[str]) -> None:
    refused_as_invalid(["ownership", "set", *flag, "--", change])


@FUZZ
@given(
    st.sampled_from(
        [
            ("auto", "cooldown_s"),
            ("auto", "stops_per_pass"),
            ("advanced", "commit_guard"),
            ("advanced", "commit_floor_bytes"),
            ("ownership", "required"),
            ("ownership", "thread_env"),
        ]
    ),
    text,
    as_json,
)
def test_any_value_of_a_known_setting(
    setting: tuple[str, str], value: str, flag: list[str]
) -> None:
    group, name = setting
    result = invoke([group, "set", *flag, "--", f"{name}={value}"])
    assert result.exit_code in {2, 3}


_BCOORD_HIDDEN = {"_child", "_supervise", "_told"}
_BCOORD_WORDS = (
    "run",
    "submit",
    "jobs",
    "wait",
    "output",
    "cancel",
    "checkpoint",
    "status",
    "enable",
    "disable",
    "config",
    "get",
    "set",
    "reset",
    "--class",
    "--mem",
    "--cpus",
    "--max-wait",
    "--timeout",
    "--bytes",
    "--thread",
    "--run-id",
    "--key",
    "--skill",
    "--json",
    "--mine",
    "--force",
    "--version",
    "--help",
    "1G",
    "codex",
)
bcoord_argv = st.lists(
    st.one_of(st.sampled_from(_BCOORD_WORDS), text.filter(_harmless)), max_size=8
).filter(lambda a: "--" not in a and not (a and a[0] in _BCOORD_HIDDEN))


def _turn_on(root: Path) -> None:
    path = root / "config" / "bcoord" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(bcoord_config.DEFAULT_TEXT, encoding="utf-8")


@FUZZ
@given(bcoord_argv)
def test_bcoord_any_argument_vector(args: list[str]) -> None:
    bcoord(args)


@FUZZ
@given(
    st.sampled_from(["run", "submit", "jobs", "wait", "output", "cancel", "status", "config"]),
    bcoord_argv,
)
def test_bcoord_any_arguments_of_a_subcommand(command: str, rest: list[str]) -> None:
    bcoord([command, *rest])


def _no_positive_size(value: str) -> bool:
    try:
        return int(bcoord_config.size(value)) <= 0
    except ValueError:
        return True


_not_more_than_zero = bad_interval
_below_zero = st.one_of(negative, st.sampled_from(["nan", "inf", "-inf"]), not_float)
_bad_claim = st.one_of(st.just(""), text.map(lambda t: f"a {t}"))
_bad_option = st.one_of(
    st.tuples(st.just("--class"), text.filter(lambda t: t not in bcoord_config.CLASSES)),
    st.tuples(st.just("--mem"), text.filter(_no_positive_size)),
    st.tuples(st.just("--cpus"), _not_more_than_zero),
    st.tuples(st.just("--max-wait"), _below_zero),
    st.tuples(st.just("--thread"), _bad_claim),
    st.tuples(st.just("--run-id"), _bad_claim),
)


@FUZZ
@given(st.sampled_from(["run", "submit"]), _bad_option)
def test_bcoord_bad_run_option_is_refused(command: str, option: tuple[str, str]) -> None:
    name, value = option
    assert bcoord([command, f"{name}={value}", "--", "never-started"]) == 2


@FUZZ
@given(st.one_of(st.just(""), st.just("k" * 257), text.map(lambda t: f"{t}\x01")))
def test_bcoord_bad_key_is_refused(key: str) -> None:
    assert bcoord(["submit", f"--key={key}", "--", "never-started"]) == 2


@FUZZ
@given(st.sampled_from(["run", "submit"]), _bad_option | st.just(("--label", "x")))
def test_bcoord_without_a_command_is_refused(command: str, option: tuple[str, str]) -> None:
    name, value = option
    assert bcoord([command, f"{name}={value}"]) == 2


@FUZZ
@given(
    st.one_of(
        st.tuples(st.just("wait"), st.just("--timeout"), _below_zero),
        st.tuples(st.just("output"), st.just("--bytes"), text.filter(_no_positive_size)),
    )
)
def test_bcoord_bad_job_option_is_refused(case: tuple[str, str, str]) -> None:
    command, option, value = case
    assert bcoord([command, "job", f"{option}={value}"]) == 2


@FUZZ
@given(
    st.sampled_from(["get", "set", "reset"]),
    st.one_of(st.sampled_from(bcoord_settings.KEYS), text),
    st.one_of(st.none(), text, st.integers().map(str), st.sampled_from(["true", '"x"', "1e999"])),
)
def test_bcoord_config(isolated: Path, deed: str, key: str, value: str | None) -> None:
    _turn_on(isolated)
    tail = [] if value is None else [value]
    assert bcoord(["config", deed, key, *tail]) in {0, 2}
    bcoord_config.load()


def test_huge_timeout() -> None:
    args = ["status", "--timeout=1e300"]
    assert CliRunner().invoke(main, args, catch_exceptions=False).exit_code == 2


@pytest.mark.parametrize("command", [["status"], ["plan", "w"], ["lease", "acquire", "w"]])
def test_url_with_a_space_in_the_host(command: list[str]) -> None:
    refused_as_invalid([*command, "--url=http://ho st:1"])


def test_lease_id_with_a_surrogate() -> None:
    args = ["lease", "renew", "\udcff"]
    assert CliRunner().invoke(main, args, catch_exceptions=False).exit_code in {2, 3}


def test_wait_that_is_no_number() -> None:
    refused_as_invalid(["reserve", "1GiB", "--wait=nan"])


@pytest.mark.parametrize(
    "args",
    [
        ["run", "--mem", "9" * 400, "--", "never-started"],
        ["output", "job", "--bytes", "9" * 400],
        ["config", "set", "memory.headroom", "9" * 400],
        ["config", "set", "jobs.output", "9" * 400],
    ],
    ids=["mem", "bytes", "headroom", "jobs-output"],
)
def test_bcoord_huge_size(isolated: Path, args: list[str]) -> None:
    _turn_on(isolated)
    assert bcoord(args) == 2


@pytest.mark.parametrize("key", ["wait.longest_s", "jobs.keep_s"])
def test_bcoord_huge_number(isolated: Path, key: str) -> None:
    _turn_on(isolated)
    assert bcoord(["config", "set", key, "9" * 400]) == 2


def test_bcoord_number_with_too_many_digits(isolated: Path) -> None:
    _turn_on(isolated)
    assert bcoord(["config", "set", "weights.batch", "9" * 5000]) == 2
