# Security Policy

## Supported versions

`ballastd` is pre-release (`0.1.0.dev0`). Security fixes target the `main`
branch only until v0.1.0 is tagged.

## Reporting a vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities.

Report privately via [GitHub Security Advisories](https://github.com/PatrickBamber/ballastd/security/advisories/new).
Include a clear description of the issue, reproduction steps or a minimal proof
of concept, and the commit hash or version affected.

## Security-relevant invariants

The following properties are enforced by code and tests; regressions in any of
them are treated as security bugs:

- **Loopback-only default bind:** binding any non-loopback address without
  configured bearer tokens is refused at startup (`ensure_bind_allowed`, exit 2).
- **Scoped bearer tokens:** tokens must be at least 16 characters, are compared
  with `hmac.compare_digest`, and `mutate` strictly implies `read`. Auth runs
  before request body parsing on all routes except `GET /health`.
- **Strict input validation:** every HTTP request, TOML config, and MCP tool
  argument model forbids unknown fields (HTTP 422 / MCP `isError`).
- **Argv-only execution:** workload drivers invoke argv lists directly; there
  is no shell mode.
- **Fail-closed state & containment:** the daemon holds an exclusive lock on
  `state_dir`, rejects symlinked or tampered state files, verifies process
  identity (`boot_id`, `pid`, `start_time_ticks`, `cgroup_path`), and credits
  memory back only after verified cgroup drain and a fresh probe sweep.
