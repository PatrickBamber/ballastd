# ballastd plugin for Claude Code

Connects Claude Code to a running [ballastd](https://github.com/PatrickBamber/ballastd)
daemon, which decides which memory-heavy local AI workloads may run at the same
time on one machine. The plugin contains:

- an MCP server entry that runs `ballast mcp`;
- a `ballastd` skill that teaches Claude to check headroom, plan before it
  starts anything, hold leases and reservations, and release them when done.

## Requirements

- The `ballast` command on your `PATH` (`uv tool install .` from a ballastd checkout).
- A reachable ballastd daemon (`ballast status` exits 0).

## Configuration

Nothing is needed for a daemon on the same machine: `ballast` reads its address
and token from `~/.config/ballastd/`. For any other daemon, set these before you
start Claude Code:

| Variable | Meaning |
| --- | --- |
| `BALLASTD_URL` | Daemon base URL. The plugin passes it to `ballast` as `BALLAST_URL`. |
| `BALLASTD_TOKEN` | Bearer token. It takes precedence over a `BALLAST_TOKEN` in your shell. A read token allows only the read-only tools. |

The plugin sets `BALLAST_URL` and `BALLAST_UDS` itself, so those two have no
effect here when you set them in your shell. No token is stored in the plugin.

Installation: [docs/PLUGINS.md](https://github.com/PatrickBamber/ballastd/blob/main/docs/PLUGINS.md).
License: Apache-2.0.
