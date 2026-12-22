"""The Claude Code and ChatGPT/Codex plugins: manifests, MCP configs, skills, hygiene."""

from __future__ import annotations

import importlib.util
import json
import re
import struct
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from click.testing import CliRunner

from ballastd import __version__
from ballastd.cli import main
from ballastd.clientconf import DEFAULT_URL, resolve_connection
from ballastd.mcp.server import TOOLS

ROOT = Path(__file__).resolve().parent.parent
PLUGINS = ROOT / "plugins"
CLAUDE = PLUGINS / "claude-code"
CHATGPT = PLUGINS / "chatgpt"
DOCS = ROOT / "docs" / "PLUGINS.md"
SKILLS = (CLAUDE / "skills/ballastd/SKILL.md", CHATGPT / "skills/ballastd/SKILL.md")
STDIO_ARGS = ["mcp", "--transport", "stdio"]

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
    assert {str(f.relative_to(PLUGINS)) for f in files} == {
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
    assert data["version"] == __version__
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
        "$schema", "name", "version", "description", "author", "homepage", "repository",
        "license", "keywords", "extensions",
    }  # fmt: skip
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
            "env_vars": ["BALLAST_URL", "BALLASTD_TOKEN"],
        }
    }
    assert load(CLAUDE / ".mcp.json")["mcpServers"] == {
        "ballastd": {
            "type": "stdio",
            "command": "ballast",
            "args": STDIO_ARGS,
            "env": {
                "BALLAST_URL": "${BALLASTD_URL:-}",
                "BALLASTD_TOKEN": "${BALLASTD_TOKEN:-}",
            },
        }
    }
    assert CliRunner().invoke(main, [*STDIO_ARGS, "--help"]).exit_code == 0


@pytest.mark.parametrize(
    ("user_env", "url", "token"),
    [
        ({}, DEFAULT_URL, None),
        (
            {"BALLASTD_URL": "https://ballast.example.com", "BALLASTD_TOKEN": "from-the-shell"},
            "https://ballast.example.com",
            "from-the-shell",
        ),
    ],
)
def test_claude_environment_reaches_the_client(
    tmp_path: Path, user_env: dict[str, str], url: str, token: str | None
) -> None:
    template = load(CLAUDE / ".mcp.json")["mcpServers"]["ballastd"]["env"]
    env = {
        name: _ENV_REFERENCE.sub(lambda m: user_env.get(m[1], ""), value)
        for name, value in template.items()
    }
    connection = resolve_connection("mutate", environ=env, config_dir=tmp_path)
    assert (connection.url, connection.token) == (url, token)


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
        "plan_workload", "acquire_lease", "release_lease",
        "reserve_memory", "renew_reservation", "release_reservation",
    } <= {call["tool"] for call in calls}  # fmt: skip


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
