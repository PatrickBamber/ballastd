"""``ballast mcp config``: ready-to-paste MCP client configuration snippets.

Secrets are never rendered: every snippet *references* an environment variable
(``BALLASTD_TOKEN`` by default) in the syntax the client expands itself. Text is
produced by :mod:`json` (and escaped TOML basic strings for Codex), so no value
can break out of its string.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from ballastd.client import DEFAULT_URL
from ballastd.ownership import CLAIMS, OwnershipSettings

__all__ = [
    "CLIENTS",
    "DEFAULT_TOKEN_ENV",
    "McpClient",
    "McpSnippet",
    "McpTransport",
    "render_snippet",
]

McpClient = Literal["claude-code", "codex", "cursor", "generic"]
McpTransport = Literal["stdio", "streamable-http"]
CLIENTS: tuple[McpClient, ...] = ("claude-code", "codex", "cursor", "generic")
DEFAULT_TOKEN_ENV = "BALLASTD_TOKEN"  # noqa: S105 - a variable name, not a secret

IDENTITY_ENV: tuple[str, ...] = (*OwnershipSettings().thread_env, *CLAIMS.values())
"""Codex passes a server only the variables that its entry names. Without these, ballastd cannot
tell which thread a reservation is for."""

_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ENV_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")

_WHERE: dict[McpClient, str] = {
    "claude-code": "project .mcp.json (merge into mcpServers), "
    "or: claude mcp add-json <name> '<the server object>'",
    "codex": "~/.codex/config.toml",
    "cursor": "~/.cursor/mcp.json or <project>/.cursor/mcp.json (merge into mcpServers)",
    "generic": "your MCP client's server configuration",
}


@dataclass(frozen=True, slots=True)
class McpSnippet:
    client: McpClient
    transport: McpTransport
    format: Literal["json", "toml"]
    content: str
    where: str

    def to_json(self) -> dict[str, Any]:
        return {
            "client": self.client,
            "transport": self.transport,
            "format": self.format,
            "where": self.where,
            "content": self.content,
        }


def _check_url(url: str) -> str:
    """The daemon base URL without a trailing slash; strict, and never echoes credentials."""
    if any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in url):
        raise ValueError("invalid daemon URL: control or whitespace characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ValueError("invalid daemon URL: cannot parse host or port") from exc
    if parts.username is not None or parts.password is not None:
        raise ValueError("invalid daemon URL: credentials are not allowed; use a token env var")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"invalid daemon URL {url!r}: need http(s)://host[:port]")
    if parts.query or parts.fragment:
        raise ValueError(f"invalid daemon URL {url!r}: no query or fragment allowed")
    if port == 0:
        raise ValueError(f"invalid daemon URL {url!r}: port 0")
    return url.rstrip("/")


def _toml_str(value: str) -> str:
    """A TOML basic string: escape quote, backslash and control characters only."""
    out = []
    for char in value:
        if char in ('"', "\\"):
            out.append("\\" + char)
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            out.append(f"\\u{ord(char):04X}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def _reference(client: McpClient, var: str) -> str:
    """How ``client`` expands environment variable ``var`` inside a config string."""
    if client == "claude-code":
        return "${%s:-}" % var  # noqa: UP031 - literal braces; empty when unset
    if client == "cursor":
        return "${env:%s}" % var  # noqa: UP031
    return "${%s}" % var  # noqa: UP031


def render_snippet(
    client: McpClient,
    transport: McpTransport,
    *,
    executable: str = "ballast",
    url: str | None = None,
    local_url: str = DEFAULT_URL,
    name: str = "ballastd",
    token_env: str | None = DEFAULT_TOKEN_ENV,
) -> McpSnippet:
    """Render the ``name`` server entry for ``client``.

    ``stdio`` runs ``ballast mcp`` as a local proxy to the daemon at ``url``. Without one,
    the entry names no address: ``ballast mcp`` then finds the daemon of this machine and its
    token file by itself, which it never uses for an address it is given.
    ``streamable-http`` connects to the daemon's own ``/mcp`` endpoint, at ``url`` or else
    at ``local_url``.
    ``token_env=None`` omits authentication (loopback daemon without tokens). The proxy
    then ignores any token in the client's environment, which is for another daemon.
    """
    if _NAME_RE.fullmatch(name) is None:
        raise ValueError(f"invalid server name {name!r} (letters, digits, '-', '_')")
    if token_env is not None and _ENV_RE.fullmatch(token_env) is None:
        raise ValueError(f"invalid environment variable name {token_env!r}")
    base = _check_url(local_url if url is None else url)
    args = ["mcp", "--transport", "stdio", *(() if url is None else ("--url", base))]
    args += ["--no-token"] if token_env is None else ["--token-env", token_env]
    if client == "codex":
        content = _codex(
            transport,
            name=name,
            executable=executable,
            args=args,
            endpoint=f"{base}/mcp",
            token_env=token_env,
        )
        return McpSnippet(client, transport, "toml", content, _WHERE[client])
    server = _json_server(
        client,
        transport,
        executable=executable,
        args=args,
        endpoint=f"{base}/mcp",
        token_env=token_env,
    )
    content = json.dumps({"mcpServers": {name: server}}, indent=2) + "\n"
    return McpSnippet(client, transport, "json", content, _WHERE[client])


def _codex(
    transport: McpTransport,
    *,
    name: str,
    executable: str,
    args: list[str],
    endpoint: str,
    token_env: str | None,
) -> str:
    lines = [f"[mcp_servers.{name}]"]
    if transport == "stdio":
        lines += [
            f"command = {_toml_str(executable)}",
            "args = [" + ", ".join(_toml_str(a) for a in args) + "]",
        ]
        passed = [*(() if token_env is None else (token_env,)), *IDENTITY_ENV]
        lines.append("env_vars = [" + ", ".join(_toml_str(name) for name in passed) + "]")
    else:
        lines.append(f"url = {_toml_str(endpoint)}")
        if token_env is not None:
            lines.append(f"bearer_token_env_var = {_toml_str(token_env)}")
    return "\n".join(lines) + "\n"


def _json_server(
    client: McpClient,
    transport: McpTransport,
    *,
    executable: str,
    args: list[str],
    endpoint: str,
    token_env: str | None,
) -> dict[str, Any]:
    server: dict[str, Any]
    if transport == "stdio":
        server = {"command": executable, "args": args}
        if client == "claude-code":
            server = {"type": "stdio", **server}
        if token_env is not None:
            server["env"] = {token_env: _reference(client, token_env)}
        return server
    server = {"url": endpoint}
    if client == "claude-code":
        server = {"type": "http", **server}
    elif client == "generic":
        server = {"type": "streamable-http", **server}
    if token_env is not None:
        server["headers"] = {"Authorization": f"Bearer {_reference(client, token_env)}"}
    return server
