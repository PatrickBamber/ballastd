# Plugins for Claude Code, Codex and ChatGPT

This repository contains two plugins. Both package the existing `ballast mcp`
server together with a `ballastd` skill, which teaches the agent to check
headroom, plan first, hold leases and reservations, and release them.

| Plugin | Directory | Format |
| --- | --- | --- |
| Claude Code | `plugins/claude-code` | `.claude-plugin/plugin.json` and `.mcp.json` |
| ChatGPT and Codex | `plugins/chatgpt` | Portable [Agent Plugins](https://agent-plugins.org) 1.0.0 `plugin.json` and `mcp.json` |

**Nothing has been submitted to a public directory**, neither Anthropic's nor
OpenAI's. Install the plugins from a checkout of this repository as described
here.

## Before you start

1. Put `ballast` on your `PATH`. From the checkout: `uv tool install .`
2. Make sure that a daemon answers: `ballast status` must exit 0.

For a daemon on the same machine, `ballast` finds the address in
`~/.config/ballastd/ballastd.toml` and the token in
`~/.config/ballastd/ballastd.env`. No plugin file contains a token.

The skill needs a read token for headroom and planning. Leases, reservations and
`drain` need a mutate token, unless the daemon runs on loopback without tokens.

## Claude Code

### Try it for one session

```sh
claude --plugin-dir ./plugins/claude-code
```

### Install it from a local marketplace

Create a marketplace directory and copy the plugin into it:

```sh
MARKET="$HOME/ballastd-claude-marketplace"
mkdir -p "$MARKET/.claude-plugin" "$MARKET/plugins"
cp -R plugins/claude-code "$MARKET/plugins/ballastd"
```

Save this as `.claude-plugin/marketplace.json` in that directory:

```json
{
  "name": "ballastd-local",
  "description": "Local ballastd plugin",
  "owner": { "name": "local" },
  "plugins": [
    {
      "name": "ballastd",
      "source": "./plugins/ballastd",
      "description": "Memory admission for local AI workloads"
    }
  ]
}
```

Then add the marketplace and install:

```sh
claude plugin marketplace add "$MARKET"
claude plugin install ballastd@ballastd-local
claude mcp list
```

`claude mcp list` should show `plugin:ballastd:ballastd` as connected. That
proves the server started, not that the daemon accepted the token, so ask Claude
to show ballastd's memory status as well. The skill is `/ballastd:ballastd`.

### Use another daemon

Set these in the shell that starts Claude Code:

```sh
export BALLASTD_URL=https://ballast.example.com
read -rs BALLASTD_TOKEN && export BALLASTD_TOKEN
```

The plugin passes `BALLASTD_URL` to `ballast` as `BALLAST_URL`, the name the CLI
reads. It always sets `BALLAST_URL` and clears `BALLAST_UDS`, so exporting those
names yourself has no effect inside the plugin. `BALLASTD_TOKEN` takes precedence
over a `BALLAST_TOKEN` in your shell. When `BALLASTD_URL` is set, `ballast` ignores
`~/.config/ballastd/ballastd.env`, so set the token too.

### Validate changes

```sh
claude plugin validate --strict ./plugins/claude-code
```

## Codex

### Install it from a local marketplace

[`plugins/chatgpt/marketplace.example.json`](../plugins/chatgpt/marketplace.example.json)
shows the format of `.agents/plugins/marketplace.json`. Paths in it are relative
to the marketplace root, the directory that contains `.agents/`.

```sh
MARKET="$HOME/ballastd-codex-marketplace"
mkdir -p "$MARKET/.agents/plugins" "$MARKET/plugins"
cp -R plugins/chatgpt "$MARKET/plugins/ballastd"
cp plugins/chatgpt/marketplace.example.json "$MARKET/.agents/plugins/marketplace.json"
codex plugin marketplace add "$MARKET"
codex plugin add ballastd@ballastd-local
codex mcp list
```

The ChatGPT desktop app reads the same kind of marketplace, from a repository or
from `~/.agents/plugins/marketplace.json`. Restart the app after you change one.

### Address and token

Codex starts a portable plugin's server with a reduced environment, without
`BALLAST_URL` and `BALLASTD_TOKEN`. The portable `mcp.json` can't refer to
environment variables either. The plugin therefore suits a **daemon on the same
machine**, whose address and token `ballast` reads from `~/.config/ballastd/`.

For the same reason such a server may not see the variable with the thread
(`BALLAST_OWNER_THREAD`, or for example `T3CODE_THREAD_ID`), so the skill tells the
agent to pass its thread as `identity`. An entry from `ballast mcp config --client codex`
names the variables, and then it is found.

For a daemon elsewhere, let Codex read the variables through its own
configuration. This prints an entry for `~/.codex/config.toml` that names the
token variable and never contains its value. A variable of its own keeps the token of
another daemon from being sent there:

```sh
ballast mcp config --client codex --url https://ballast.example.com \
  --token-env SERVER_BALLASTD_TOKEN
ballast mcp config --client codex --transport streamable-http \
  --url https://ballast.example.com --token-env SERVER_BALLASTD_TOKEN
```

The first entry runs `ballast mcp` locally, the second connects straight to the
daemon's `/mcp`. Disable the plugin's own server so that only one remains:

```toml
[plugins."ballastd@ballastd-local".mcp_servers.ballastd]
enabled = false
```

`plugins/chatgpt/.mcp.json` holds the same server for hosts that use the older
`.codex-plugin/plugin.json` layout. It forwards `BALLAST_URL` and
`BALLASTD_TOKEN` by name. Codex ignores this file when it finds the portable
`plugin.json`.

## ChatGPT

ChatGPT on the web can't start a program on your machine. It needs a connection
to an MCP server: a Secure MCP Tunnel for a private daemon, or a public HTTPS
endpoint. Custom MCP servers must be allowed for your account or workspace.

Everyone who can use the connection acts with the token behind it. Start with a
read token, and use a mutate token only if ChatGPT should start and stop
workloads.

### Secure MCP Tunnel

OpenAI's [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
connects outwards, so the daemon stays on loopback. You need a `tunnel_id` from
the Platform tunnel settings, `tunnel-client`, and its runtime API key in
`CONTROL_PLANE_API_KEY`.

1. Start a loopback MCP proxy with the token that ChatGPT may use:

   ```sh
   read -rs BALLASTD_TOKEN && [ -n "$BALLASTD_TOKEN" ] && export BALLASTD_TOKEN &&
     ballast mcp --transport streamable-http --port 7434 \
       --url http://127.0.0.1:7433 --token-env BALLASTD_TOKEN
   ```

   Keep `--token-env`. Without it, a `BALLAST_TOKEN` in your shell wins over the
   token you typed. With an empty `BALLASTD_TOKEN`, `ballast` looks for another
   token, so the command stops if you enter nothing. With a read token, the
   daemon refuses every tool that changes something. Every process on this machine can reach
   the proxy and act with that token.
2. In another terminal, point `tunnel-client` at the proxy:

   ```sh
   tunnel-client init --profile ballastd --tunnel-id "$TUNNEL_ID" \
     --mcp-server-url http://127.0.0.1:7434/mcp
   tunnel-client doctor --profile ballastd --explain
   tunnel-client run --profile ballastd
   ```

3. In [ChatGPT Plugins](https://chatgpt.com/plugins), select the plus button,
   then **Add custom MCP server**. Under **Connection** choose **Tunnel** and
   select your tunnel.

`tunnel-client` can also run the stdio server itself, with
`--mcp-command "ballast mcp --transport stdio"` instead of `--mcp-server-url`.
Use that only if ChatGPT may change things: the server then picks its token in
the CLI's usual order, which includes `BALLAST_TOKEN` and
`~/.config/ballastd/ballastd.env`, and that file usually holds a mutate token.

A tunnel request may take at most 120 seconds. A workload that starts more slowly
makes `acquire_lease` time out in ChatGPT although the daemon finishes the
launch. Start such workloads with `ballast lease acquire`, or look for the lease
in `get_status` before you try again.

### Public HTTPS endpoint

The daemon serves streamable HTTP MCP at `/mcp`. It speaks plain HTTP, so put a
TLS reverse proxy in front of it and configure bearer tokens. ballastd refuses to
bind a non-loopback address without them. The endpoint is then
`https://ballast.example.com/mcp`, and clients send the token in the
`Authorization` header. In a portable `mcp.json` the pattern is:

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
  "mcpServers": {
    "ballastd": {
      "type": "streamable-http",
      "url": "https://ballast.example.com/mcp"
    }
  }
}
```

Do not add the token there: headers in `mcp.json` are literal and visible to
everyone who has the package. Supply it when you set up the connection, if your
client offers that. ballastd has no OAuth, so ChatGPT connections that require an
OAuth sign-in don't work with it, and a remote plugin that relies on its fixed
tokens can't enter OpenAI's public directory. Prefer the tunnel for private use.

## What was tested

Installation from a local marketplace, the MCP handshake and skill discovery were
tested with Claude Code 2.1.354 and Codex CLI 0.177.4 on Linux against a demo
daemon, as was the read-token proxy. The ChatGPT steps, including
`tunnel-client`, follow OpenAI's documentation and have not been run.
