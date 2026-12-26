"""``ballast mcp config`` snippets, and backward compatibility of ``ballast mcp``."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from hypothesis import given
from hypothesis import strategies as st

from ballastd import cli
from ballastd.cli import EXIT_INVALID, main
from ballastd.client import DaemonUnreachable
from ballastd.mcp.clientconfig import CLIENTS, IDENTITY_ENV, McpClient, McpTransport, render_snippet

TRANSPORTS: tuple[McpTransport, ...] = ("stdio", "streamable-http")
EXE = "/opt/ballast/bin/ballast"
STDIO_ARGS = ["mcp", "--transport", "stdio", "--token-env", "BALLASTD_TOKEN"]


def load(client: McpClient, transport: McpTransport, **kw: Any) -> dict[str, Any]:
    snippet = render_snippet(client, transport, executable=EXE, **kw)
    servers: dict[str, Any] = (
        tomllib.loads(snippet.content)["mcp_servers"]
        if snippet.format == "toml"
        else json.loads(snippet.content)["mcpServers"]
    )
    return servers


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_every_snippet_parses_and_never_embeds_secrets(
    client: McpClient, transport: McpTransport
) -> None:
    snippet = render_snippet(client, transport, executable=EXE)
    assert snippet.format == ("toml" if client == "codex" else "json")
    assert "BALLASTD_TOKEN" in snippet.content
    server = load(client, transport)["ballastd"]
    if transport == "stdio":
        assert server["command"] == EXE
        assert server["args"] == STDIO_ARGS
    else:
        assert server["url"] == "http://127.0.0.1:7433/mcp"
    assert snippet.to_json()["content"] == snippet.content
    unauthenticated = render_snippet(client, transport, executable=EXE, token_env=None)
    assert "TOKEN" not in unauthenticated.content
    assert ("--no-token" in unauthenticated.content) == (transport == "stdio")
    assert "--token-env" not in unauthenticated.content
    assert "Authorization" not in unauthenticated.content


def test_client_specific_forms() -> None:
    claude = load("claude-code", "stdio")["ballastd"]
    assert claude["type"] == "stdio"
    assert claude["env"] == {"BALLASTD_TOKEN": "${BALLASTD_TOKEN:-}"}
    claude_http = load("claude-code", "streamable-http")["ballastd"]
    assert claude_http["type"] == "http"
    assert claude_http["headers"] == {"Authorization": "Bearer ${BALLASTD_TOKEN:-}"}
    cursor = load("cursor", "streamable-http")["ballastd"]
    assert cursor["headers"] == {"Authorization": "Bearer ${env:BALLASTD_TOKEN}"}
    assert load("cursor", "stdio")["ballastd"]["env"] == {"BALLASTD_TOKEN": "${env:BALLASTD_TOKEN}"}
    codex = load("codex", "stdio")["ballastd"]
    assert codex["env_vars"] == ["BALLASTD_TOKEN", *IDENTITY_ENV]
    assert load("codex", "streamable-http")["ballastd"] == {
        "url": "http://127.0.0.1:7433/mcp",
        "bearer_token_env_var": "BALLASTD_TOKEN",
    }
    assert load("generic", "streamable-http")["ballastd"]["type"] == "streamable-http"


def test_custom_name_url_and_token_env() -> None:
    servers = load(
        "codex",
        "stdio",
        name="gpu-box",
        url="https://127.0.0.1:9000/",
        token_env="MY_TOKEN",  # noqa: S106
    )
    assert servers["gpu-box"]["args"][-3:] == ["https://127.0.0.1:9000", "--token-env", "MY_TOKEN"]
    assert servers["gpu-box"]["env_vars"] == ["MY_TOKEN", *IDENTITY_ENV]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "bad name"},
        {"name": "x]\n[evil"},
        {"name": ""},
        {"token_env": "1X"},
        {"token_env": "A-B"},
        {"url": "ftp://x"},
        {"url": "http://a b"},
    ],
)
def test_invalid_inputs(kwargs: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="invalid"):
        render_snippet("codex", "stdio", **kwargs)


@given(st.text(st.characters(codec="utf-8"), min_size=1))
def test_executable_is_escaped(executable: str) -> None:
    for client in ("codex", "generic"):
        snippet = render_snippet(client, "stdio", executable=executable)
        if snippet.format == "toml":
            assert (
                tomllib.loads(snippet.content)["mcp_servers"]["ballastd"]["command"] == executable
            )
        else:
            assert json.loads(snippet.content)["mcpServers"]["ballastd"]["command"] == executable


# -- CLI -------------------------------------------------------------------------------


def test_cli_mcp_config() -> None:
    result = CliRunner().invoke(
        main,
        ["mcp", "config", "--client", "codex", "--transport", "streamable-http"],
    )
    assert result.exit_code == 0, result.output
    assert tomllib.loads(result.stdout)["mcp_servers"]["ballastd"]["url"].endswith("/mcp")
    assert "~/.codex/config.toml" in result.stderr
    as_json = CliRunner().invoke(
        main, ["mcp", "config", "--client", "claude-code", "--json", "--executable", EXE]
    )
    assert as_json.exit_code == 0, as_json.output
    data = json.loads(as_json.stdout)
    assert data["client"] == "claude-code"
    server = json.loads(data["content"])["mcpServers"]["ballastd"]
    assert server["command"] == str(Path(EXE).absolute())
    no_token = CliRunner().invoke(main, ["mcp", "config", "--no-token"])
    assert "TOKEN" not in no_token.stdout
    bad = CliRunner().invoke(main, ["mcp", "config", "--name", "a b", "--json"])
    assert bad.exit_code == EXIT_INVALID
    assert json.loads(bad.stdout)["error"]["code"] == "invalid_argument"


def test_the_entry_follows_the_configured_daemon(tmp_path: Path) -> None:
    conf = tmp_path / "ballastd"
    conf.mkdir()
    (conf / "ballastd.toml").write_text('[api]\nhost = "0.0.0.0"\nport = 8091\n')

    def entry(*options: str, **env: str) -> dict[str, Any]:
        line = ["mcp", "config", *options]
        given = {"XDG_CONFIG_HOME": str(tmp_path), "BALLAST_URL": "", **env}
        done = CliRunner().invoke(main, line, env=given)
        assert done.exit_code == 0, done.output
        found: dict[str, Any] = json.loads(done.stdout)["mcpServers"]["ballastd"]
        return found

    http = ("--transport", "streamable-http")
    assert entry()["args"] == STDIO_ARGS
    assert entry(*http)["url"] == "http://127.0.0.1:8091/mcp"
    named = "https://ballast.example.com"
    for options, env in (((), {"BALLAST_URL": named}), (("--url", named), {})):
        assert entry(*options, **env)["args"][3:5] == ["--url", named]
        assert entry(*options, *http, **env)["url"] == f"{named}/mcp"


def test_cli_mcp_config_default_executable_is_absolute() -> None:
    result = CliRunner().invoke(main, ["mcp", "config", "--client", "generic"])
    command = json.loads(result.stdout)["mcpServers"]["ballastd"]["command"]
    assert command == "ballast" or Path(command).is_absolute()


def test_cli_mcp_server_options_still_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    """``ballast mcp --transport ...`` (no subcommand) still runs the server."""
    seen: list[str] = []

    async def fake_stdio(server: object) -> None:
        seen.append(type(server).__name__)

    from ballastd.mcp import transports  # noqa: PLC0415

    monkeypatch.setattr(transports, "run_stdio", fake_stdio)
    result = CliRunner().invoke(
        main, ["mcp", "--transport", "stdio", "--url", "http://127.0.0.1:1"]
    )
    assert result.exit_code == 0, result.output
    assert seen == ["McpServer"]
    refused = CliRunner().invoke(
        main, ["mcp", "--transport", "streamable-http", "--host", "0.0.0.0"]
    )
    assert refused.exit_code == EXIT_INVALID
    help_text = CliRunner().invoke(main, ["mcp", "--help"]).output
    assert "--transport" in help_text
    assert "config" in help_text


@pytest.mark.parametrize("var", ["BALLAST_TOKEN", "BALLASTD_TOKEN"])
def test_client_token_env_vars(monkeypatch: pytest.MonkeyPatch, var: str) -> None:
    tokens: list[str | None] = []

    class Recorder:
        def __init__(self, url: str, *, uds: str | None, token: str | None, timeout: float):
            tokens.append(token)

        def call(self, *_: object) -> dict[str, Any]:
            raise DaemonUnreachable("stop here")

    monkeypatch.delenv("BALLAST_TOKEN", raising=False)
    monkeypatch.delenv("BALLASTD_TOKEN", raising=False)
    monkeypatch.setattr(cli, "BallastClient", Recorder)
    CliRunner().invoke(main, ["plan", "w"], env={var: "t" * 16})
    CliRunner().invoke(main, ["plan", "w"], env={var: ""})
    assert tokens == ["t" * 16, None]


# -- regression: interrogate review ------------------------------------------------------


@pytest.mark.parametrize("client", CLIENTS)
def test_custom_token_env_reaches_the_stdio_proxy(client: McpClient) -> None:
    """The spawned `ballast mcp` is told which variable to read, and the client passes it."""
    server = load(client, "stdio", token_env="MY_TOKEN")["ballastd"]  # noqa: S106
    assert server["args"][-2:] == ["--token-env", "MY_TOKEN"]
    if client == "codex":
        assert server["env_vars"] == ["MY_TOKEN", *IDENTITY_ENV]
    else:
        assert list(server["env"]) == ["MY_TOKEN"]


@pytest.mark.parametrize(
    ("url", "secret"),
    [
        ("http://" + "user:" + "hunter2hunter2" + "@127.0.0.1:7433", "hunter2hunter2"),
        ("http://" + "hunter2hunter2" + "@127.0.0.1:7433", "hunter2hunter2"),
        ("http://127.0.0.1:7433/?q=1", None),
        ("http://127.0.0.1:7433/#frag", None),
        ("http://127.0.0.1:99999", None),
        ("http://127.0.0.1:0", None),
        ("http://127.0.0.1:abc", None),
        ("http://:7433", None),
        ("http:///mcp", None),
        ("ftp://127.0.0.1", None),
        ("127.0.0.1:7433", None),
        ("http://127.0.0.1:7433\n", None),
        ("http://127.0.0.1\x7f", None),
    ],
)
def test_url_validation_is_strict_and_hides_credentials(url: str, secret: str | None) -> None:
    with pytest.raises(ValueError, match="invalid daemon URL") as exc:
        render_snippet("generic", "stdio", url=url)
    if secret is not None:
        assert secret not in str(exc.value)


def test_url_validation_accepts_hosts() -> None:
    for url in ("http://localhost:7433", "https://[::1]:7433/", "http://127.0.0.1"):
        render_snippet("generic", "streamable-http", url=url)


def test_cli_mcp_config_ignores_bad_daemon_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """`mcp config` builds no daemon client, so a bad BALLAST_URL cannot break it."""
    monkeypatch.setenv("BALLAST_URL", "ftp://bad")
    result = CliRunner().invoke(main, ["mcp", "config", "--url", "http://127.0.0.1:7433", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["client"] == "generic"
    broken = CliRunner().invoke(main, ["mcp", "--transport", "stdio"])
    assert broken.exit_code == EXIT_INVALID  # the server itself still validates it


def test_cli_mcp_reads_custom_token_env(monkeypatch: pytest.MonkeyPatch) -> None:
    tokens: list[str | None] = []

    class Recorder:
        def __init__(self, url: str, *, uds: str | None, token: str | None, timeout: float):
            tokens.append(token)

    async def fake_stdio(server: object) -> None:
        return None

    from ballastd.mcp import transports  # noqa: PLC0415

    monkeypatch.setattr(transports, "run_stdio", fake_stdio)
    monkeypatch.setattr(cli, "BallastClient", Recorder)
    monkeypatch.setattr("ballastd.mcp.backends.RemoteBackend", lambda client, _environ=None: client)
    env = {"MY_TOKEN": "m" * 16, "BALLASTD_TOKEN": "d" * 16}
    assert CliRunner().invoke(main, ["mcp", "--token-env", "MY_TOKEN"], env=env).exit_code == 0
    assert CliRunner().invoke(main, ["mcp"], env=env).exit_code == 0
    # An unset --token-env variable falls back to the usual (mutate-role) resolution.
    assert CliRunner().invoke(main, ["mcp", "--token-env", "UNSET_VAR"], env=env).exit_code == 0
    no_tokens = {"BALLASTD_TOKEN": "", "MY_TOKEN": ""}
    assert (
        CliRunner().invoke(main, ["mcp", "--token-env", "MY_TOKEN"], env=no_tokens).exit_code == 0
    )
    assert tokens == ["m" * 16, "d" * 16, "d" * 16, None]
    tokens.clear()
    elsewhere = ["mcp", "--url", "https://ballast.example.com", "--token-env"]
    everything = {
        "BALLAST_TOKEN": "a" * 16,
        "BALLASTD_TOKEN": "b" * 16,
        "BALLASTD_MUTATE_TOKEN": "c" * 16,
    }
    unset = CliRunner().invoke(main, [*elsewhere, "MY_TOKEN"], env=everything)
    assert unset.exit_code == 0
    assert "MY_TOKEN is not set" in unset.stderr
    for args, extra in (
        (["MY_TOKEN"], {"MY_TOKEN": "m" * 16}),
        (["MY_TOKEN", "--token", "t" * 16], {}),
        (["BALLASTD_TOKEN"], {"BALLASTD_TOKEN": ""}),
    ):
        done = CliRunner().invoke(main, [*elsewhere, *args], env=everything | extra)
        assert done.exit_code == 0
    none = CliRunner().invoke(main, [*elsewhere[:-1], "--no-token"], env=everything)
    assert none.exit_code == 0
    assert tokens == [None, "m" * 16, "t" * 16, "a" * 16, None]
    both = CliRunner().invoke(main, [*elsewhere, "MY_TOKEN", "--no-token"], env=everything)
    assert both.exit_code == EXIT_INVALID
    bad = CliRunner().invoke(main, ["mcp", "--token-env", "1BAD"])
    assert bad.exit_code == EXIT_INVALID
