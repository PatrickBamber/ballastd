# ballastd plugin for ChatGPT and Codex

A portable [Agent Plugins](https://agent-plugins.org) package that connects Codex
and ChatGPT to a running [ballastd](https://github.com/PatrickBamber/ballastd)
daemon.

| File | Role |
| --- | --- |
| `plugin.json` | Portable manifest, with OpenAI presentation under `extensions.com.openai` |
| `mcp.json` | Portable MCP configuration. This is the file Codex loads with this manifest. |
| `.mcp.json` | The same server for hosts that use the older `.codex-plugin` layout, forwarding two variables by name |
| `skills/ballastd/SKILL.md` | Workflow instructions |
| `marketplace.example.json` | Example for `.agents/plugins/marketplace.json` |

`mcp.json` has no way to refer to an environment variable, and Codex doesn't pass
`BALLAST_URL` or `BALLASTD_TOKEN` on to a portable plugin's server. `ballast`
therefore reads the address and token of a local daemon from
`~/.config/ballastd/`. For a daemon elsewhere, register the server in
`~/.codex/config.toml` instead.

Installation, remote daemons and Secure MCP Tunnel:
[docs/PLUGINS.md](https://github.com/PatrickBamber/ballastd/blob/main/docs/PLUGINS.md).
License: Apache-2.0.
