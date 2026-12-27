"""The Claude Code and ChatGPT/Codex plugins: manifests, MCP configs, skills, hygiene."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tokenize
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from click.testing import CliRunner

from ballastd import __version__
from ballastd.cli import main
from ballastd.clientconf import DEFAULT_URL, Connection, resolve_connection
from ballastd.mcp.clientconfig import IDENTITY_ENV
from ballastd.mcp.server import TOOLS

ROOT = Path(__file__).resolve().parent.parent
PLUGINS = ROOT / "plugins"
CLAUDE = PLUGINS / "claude-code"
CHATGPT = PLUGINS / "chatgpt"
DOCS = ROOT / "docs" / "PLUGINS.md"
SKILLS = (CLAUDE / "skills/ballastd/SKILL.md", CHATGPT / "skills/ballastd/SKILL.md")
STDIO_ARGS = ["mcp", "--transport", "stdio", "--token-env", "BALLASTD_TOKEN"]

_FENCE = re.compile(r"^( *)```(\w+)\n(.*?)^\1```$", re.MULTILINE | re.DOTALL)
_ENV_REFERENCE = re.compile(r"\$\{([A-Z_]+):-\}")
_PLUGIN_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_CREDENTIAL_KEY = re.compile(r"token|secret|password|authorization|api_?key|bearer", re.IGNORECASE)


def _load_hygiene() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_hygiene", ROOT / "scripts" / "check_hygiene.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_hygiene"] = module
    spec.loader.exec_module(module)
    return module


def load(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text("utf-8"))
    assert isinstance(data, dict)
    return data


def fenced(path: Path, language: str) -> list[str]:
    return [m[3] for m in _FENCE.finditer(path.read_text("utf-8")) if m[2] == language]


def frontmatter(path: Path) -> dict[str, str]:
    """The frontmatter as plain ``key: value`` lines, the only YAML these skills use."""
    text = path.read_text("utf-8")
    assert text.startswith("---\n")
    header, separator, body = text.removeprefix("---\n").partition("\n---\n")
    assert separator
    assert body.strip()
    fields: dict[str, str] = {}
    for line in header.splitlines():
        match = re.fullmatch(r"([a-z-]+): (\S.*)", line)
        assert match is not None, f"not a plain scalar: {line!r}"
        key, value = match.groups()
        assert key not in fields
        assert ": " not in value
        assert " #" not in value
        assert value[0] not in "\"'[]{}>|*&!%@`#-?:,"
        fields[key] = value
    return fields


def strings(value: object, key: str = "") -> list[tuple[str, str]]:
    """Every string in a JSON value, with the nearest object key above it."""
    if isinstance(value, dict):
        return [pair for k, v in value.items() for pair in strings(v, k)]
    if isinstance(value, list):
        return [pair for v in value for pair in strings(v, key)]
    return [(key, value)] if isinstance(value, str) else []


def test_every_plugin_json_file_is_a_valid_object() -> None:
    files = sorted(PLUGINS.rglob("*.json"))
    assert {f.relative_to(PLUGINS).as_posix() for f in files} == {
        "chatgpt/.mcp.json",
        "chatgpt/marketplace.example.json",
        "chatgpt/mcp.json",
        "chatgpt/plugin.json",
        "claude-code/.claude-plugin/plugin.json",
        "claude-code/.mcp.json",
    }
    for file in files:
        assert load(file)


@pytest.mark.parametrize(
    "manifest", [CLAUDE / ".claude-plugin/plugin.json", CHATGPT / "plugin.json"]
)
def test_manifest_identity_matches_the_package(manifest: Path) -> None:
    data = load(manifest)
    assert data["name"] == "ballastd"
    assert _PLUGIN_NAME.fullmatch(data["name"])
    assert data["version"] == __version__.replace(".dev", "-dev.")
    assert data["license"] == "Apache-2.0"
    assert data["repository"] == "https://github.com/PatrickBamber/ballastd"
    assert data["description"]
    assert data["author"]["name"]
    assert "mcp" in data["keywords"]
    assert len(data["keywords"]) == len(set(data["keywords"]))


def test_claude_manifest_paths_exist() -> None:
    data = load(CLAUDE / ".claude-plugin/plugin.json")
    assert data["displayName"] == "ballastd"
    for key in ("skills", "icon"):
        assert data[key].startswith("./")
        assert (CLAUDE / data[key]).exists()


def test_portable_manifest_follows_the_agent_plugins_schema() -> None:
    data = load(CHATGPT / "plugin.json")
    assert data["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
    assert set(data) <= {
        "$schema",
        "name",
        "version",
        "description",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
        "extensions",
    }
    assert set(data["author"]) <= {"name", "email", "url"}
    interface = data["extensions"]["com.openai"]["interface"]
    assert interface["displayName"] == "ballastd"
    assert re.fullmatch(r"#[0-9A-F]{6}", interface["brandColor"])
    for key in ("composerIcon", "logo"):
        assert interface[key].startswith("./assets/")
        assert (CHATGPT / interface[key]).is_file()


@pytest.mark.parametrize("icon", [CLAUDE / ".claude-plugin/icon.png", CHATGPT / "assets/icon.png"])
def test_icons_are_square_png_files(icon: Path) -> None:
    raw = icon.read_bytes()
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    width, height = struct.unpack(">II", raw[16:24])
    assert width == height == 512


def test_mcp_configs_run_the_stdio_server() -> None:
    portable = load(CHATGPT / "mcp.json")
    assert set(portable) == {"$schema", "mcpServers"}
    assert portable["$schema"] == "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
    assert portable["mcpServers"] == {
        "ballastd": {"type": "stdio", "command": "ballast", "args": STDIO_ARGS}
    }
    assert load(CHATGPT / ".mcp.json")["mcpServers"] == {
        "ballastd": {
            "command": "ballast",
            "args": STDIO_ARGS,
            "env_vars": ["BALLAST_URL", "BALLASTD_TOKEN", *IDENTITY_ENV],
        }
    }
    assert load(CLAUDE / ".mcp.json")["mcpServers"] == {
        "ballastd": {
            "type": "stdio",
            "command": "ballast",
            "args": STDIO_ARGS,
            "env": {
                "BALLAST_URL": "${BALLASTD_URL:-}",
                "BALLAST_UDS": "",
                "BALLASTD_TOKEN": "${BALLASTD_TOKEN:-}",
            },
        }
    }
    assert CliRunner().invoke(main, [*STDIO_ARGS, "--help"]).exit_code == 0


def connection_of(
    monkeypatch: pytest.MonkeyPatch, args: list[str], env: Mapping[str, str]
) -> Connection:
    """The daemon and token that ``ballast ARGS`` would use with exactly ``env``."""
    resolved: list[Connection] = []

    def record(*call: Any, **options: Any) -> Connection:
        resolved.append(resolve_connection(*call, **options))
        return resolved[-1]

    async def no_stdio(_: object) -> None:
        return None

    monkeypatch.setattr("ballastd.cli.resolve_connection", record)
    monkeypatch.setattr("ballastd.mcp.transports.run_stdio", no_stdio)
    monkeypatch.setattr("ballastd.winloop.run_app", lambda *_, **__: None)
    cleared = dict.fromkeys(name for name in os.environ if name.startswith("BALLAST"))
    result = CliRunner().invoke(main, args, env={**cleared, **env})
    assert result.exit_code == 0, result.output
    (connection,) = resolved
    return connection


AMBIENT = {
    "BALLAST_TOKEN": "ambient-mutate",
    "BALLASTD_MUTATE_TOKEN": "ambient-daemon-mutate",
    "BALLAST_URL": "http://127.0.0.1:1",
    **({} if sys.platform == "win32" else {"BALLAST_UDS": "/run/other.sock"}),
}


@pytest.mark.parametrize("ambient", [{}, AMBIENT], ids=["clean", "ambient"])
def test_claude_plugin_uses_the_documented_url_and_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ambient: dict[str, str]
) -> None:
    server = load(CLAUDE / ".mcp.json")["mcpServers"]["ballastd"]
    shell = {
        **ambient,
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path),
        "BALLASTD_URL": "https://ballast.example.com",
        "BALLASTD_TOKEN": "chosen-read",
    }
    configured = {
        name: _ENV_REFERENCE.sub(lambda m: shell.get(m[1], ""), value)
        for name, value in server["env"].items()
    }
    connection = connection_of(monkeypatch, server["args"], {**shell, **configured})
    assert (connection.url, connection.uds) == ("https://ballast.example.com", None)
    assert connection.token == "chosen-read"


def test_claude_plugin_defaults_to_the_local_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = load(CLAUDE / ".mcp.json")["mcpServers"]["ballastd"]
    configured = {n: _ENV_REFERENCE.sub("", value) for n, value in server["env"].items()}
    home = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path)}
    connection = connection_of(monkeypatch, server["args"], {**home, **configured})
    assert (connection.url, connection.uds, connection.token) == (DEFAULT_URL, None, None)


@pytest.mark.parametrize("config", ["mcp.json", ".mcp.json"])
def test_chatgpt_configs_prefer_the_plugin_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str
) -> None:
    server = load(CHATGPT / config)["mcpServers"]["ballastd"]
    env = {**AMBIENT, "XDG_CONFIG_HOME": str(tmp_path), "BALLASTD_TOKEN": "chosen-read"}
    assert connection_of(monkeypatch, server["args"], env).token == "chosen-read"


@pytest.mark.skipif(sys.platform == "win32", reason="the bash found there can be that of WSL")
@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("typed", ["chosen-read", ""], ids=["token", "empty"])
def test_documented_tunnel_proxy_uses_only_the_typed_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typed: str
) -> None:
    """Runs the documented shell block with a stub ``ballast``, then resolves what it got."""
    (block,) = (b for b in fenced(DOCS, "sh") if "--port 7434" in b)
    captured = tmp_path / "captured"
    stub = tmp_path / "ballast"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$BALLASTD_TOKEN" "$@" > "$CAPTURED"\n', "utf-8")
    stub.chmod(0o755)
    env = {**AMBIENT, "PATH": f"{tmp_path}{os.pathsep}{os.defpath}", "CAPTURED": str(captured)}
    bash = shutil.which("bash")
    assert bash is not None
    subprocess.run([bash, "-c", block], input=f"{typed}\n", env=env, text=True, check=False)
    if not typed:
        assert not captured.exists()
        return
    token, *args = captured.read_text("utf-8").splitlines()
    shell = {**AMBIENT, "XDG_CONFIG_HOME": str(tmp_path), "BALLASTD_TOKEN": token}
    connection = connection_of(monkeypatch, args, shell)
    assert (connection.url, connection.uds) == ("http://127.0.0.1:7433", None)
    assert connection.token == "chosen-read"


@pytest.mark.parametrize(
    "source",
    [
        "scripts/check_release_package.py",
        "src/ballastd/drivers/windows_process.py",
        "src/ballastd/probes/windows_jobs.py",
        "src/ballastd/probes/windows_scope.py",
        "src/ballastd/win32.py",
        "tests/test_plugins.py",
        "tests/test_release_package.py",
        "tests/test_windows_process.py",
        "tests/windows_fakes.py",
    ],
)
def test_sources_that_explain_themselves_in_docstrings_have_no_comments(source: str) -> None:
    with (ROOT / source).open("rb") as handle:
        comments = [t for t in tokenize.tokenize(handle.readline) if t.type == tokenize.COMMENT]
    assert [t.string for t in comments if not (t.start[0] == 1 and t.string[:2] == "#!")] == []


def test_example_marketplace_lists_the_plugin() -> None:
    market = load(CHATGPT / "marketplace.example.json")
    assert _PLUGIN_NAME.fullmatch(market["name"])
    assert market["interface"]["displayName"]
    (entry,) = market["plugins"]
    assert entry["name"] == load(CHATGPT / "plugin.json")["name"]
    assert entry["source"] == {"source": "local", "path": "./plugins/ballastd"}
    assert entry["policy"] == {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}
    assert entry["category"]


@pytest.mark.parametrize("skill", SKILLS, ids=["claude-code", "chatgpt"])
def test_skill_frontmatter(skill: Path) -> None:
    fields = frontmatter(skill)
    assert set(fields) == {"name", "description"}
    assert fields["name"] == skill.parent.name == "ballastd"
    assert 50 <= len(fields["description"]) <= 1024
    assert not re.search(r"[<>]", fields["description"])


@pytest.mark.parametrize("skill", SKILLS, ids=["claude-code", "chatgpt"])
def test_skill_covers_every_tool_with_valid_arguments(skill: Path) -> None:
    text = skill.read_text("utf-8")
    tools = {tool.name: tool for tool in TOOLS}
    assert [name for name in tools if f"`{name}`" not in text] == []
    calls = [json.loads(block) for block in fenced(skill, "json")]
    for call in calls:
        assert set(call) == {"tool", "arguments"}
        tools[call["tool"]].arguments.model_validate(call["arguments"])
    assert {
        "plan_workload",
        "acquire_lease",
        "release_lease",
        "reserve_memory",
        "renew_reservation",
        "release_reservation",
    } <= {call["tool"] for call in calls}


@pytest.mark.parametrize("skill", SKILLS, ids=["claude-code", "chatgpt"])
def test_skill_limits_evictions_to_what_the_user_approved(skill: Path) -> None:
    calls = [json.loads(block) for block in fenced(skill, "json")]
    assert any(call["arguments"].get("approved_victims") for call in calls)
    text = skill.read_text("utf-8")
    assert "`approved_victims`" in text
    assert "`eviction_not_approved`" in text


def test_llms_txt_covers_every_platform_in_its_install_heading() -> None:
    text = (ROOT / "llms.txt").read_text("utf-8")
    (heading,) = re.findall(r"^## Install.*$", text, re.MULTILINE)
    for name in ("Linux", "macOS", "Windows", "Python 3.11+"):
        assert name in heading


def test_docs_examples_are_valid() -> None:
    claude_market, remote = (json.loads(block) for block in fenced(DOCS, "json"))
    assert claude_market["plugins"][0]["name"] == "ballastd"
    assert claude_market["plugins"][0]["source"] == "./plugins/ballastd"
    assert remote["$schema"] == load(CHATGPT / "mcp.json")["$schema"]
    assert remote["mcpServers"]["ballastd"] == {
        "type": "streamable-http",
        "url": "https://ballast.example.com/mcp",
    }
    text = " ".join(DOCS.read_text("utf-8").split())
    assert "Nothing has been submitted to a public directory" in text


def test_plugins_contain_no_secrets_or_private_details() -> None:
    hygiene = _load_hygiene()
    files = [f for f in PLUGINS.rglob("*") if f.is_file()]
    assert hygiene.scan_paths([*files, DOCS], root=ROOT) == []
    for file in PLUGINS.rglob("*.json"):
        for key, value in strings(load(file)):
            if _CREDENTIAL_KEY.search(key):
                assert _ENV_REFERENCE.fullmatch(value), f"{file}: literal value for {key}"
