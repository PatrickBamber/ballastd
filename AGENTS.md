# AGENTS.md

ballastd: single-host daemon that admits, leases, evicts and verifies release
of memory-heavy local AI workloads across unified (UMA) and split (VRAM + RAM)
memory pools. CLI: `ballast`. Python ≥ 3.11, Apache-2.0.

## Commands

```sh
.venv/bin/pytest -q                  # all tests, incl. real-daemon E2E (tests/test_e2e_daemon.py)
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/mypy src tests             # strict
python3 scripts/check_hygiene.py     # tracked-file OSS hygiene scan
ballast serve --config ballastd.toml [--demo|--fake] [--port N] [--uds PATH]
ballast status|plan W|run W -- CMD…|init --detect|doctor|calibrate|config check F|state check DB
ballast mcp --transport stdio|streamable-http
```

All must pass with zero warnings before committing. Verification runbook:
`docs/verify-ballastd.md`.

## Layout (`src/ballastd/`)

| Path | Role |
| --- | --- |
| `ledger.py`, `lease.py`, `lifecycle.py`, `topology.py` | Pure core: headroom equation, gates, leases, state machine (mirrors `formal/BallastdLedger.tla`) |
| `store/` | Fail-closed SQLite WAL store + forward-only migrations |
| `orchestrator/` | Async engine (admit/evict/start/stop), planner, PSI guard, reaper, crash recovery |
| `probes/`, `drivers/` | Host observation; argv-only drivers (`process` = cgroup v2, `demo`, `fake`) |
| `api/` | FastAPI server, auth, runtime wiring, service layer, strict schemas |
| `mcp/` | JSON-RPC 2.0 MCP server (stdio + streamable HTTP) |
| `cli.py`, `client.py` | `ballast` CLI and blocking HTTP/UDS client |
| `doctor.py`, `hostsetup.py` | Read-only doctor, `init` config rendering, `calibrate` |

## Invariants (do not break)

- Every request/config/tool-argument model forbids unknown fields (HTTP 422 / MCP `isError`).
- Never bind a non-loopback address without bearer tokens (`ensure_bind_allowed`, exit 2).
- Tokens: ≥16 chars, compared with `hmac.compare_digest` against all tokens; `mutate` ⊇ `read`.
- Memory is credited back only after *verified* release (driver + cgroup drained + fresh sweep).
- Store and ledger mutate together in one synchronous critical section; recovery runs before serving.
- Drivers launch argv only; there is no shell mode.
- Tests never touch host services: use `fake`/`demo` drivers, temp dirs, loopback, marker-tagged children.
- No personal paths, LAN/VPN IPs, secrets or org names in tracked files.

## HTTP API

`GET /health` (open) · `GET /ready` · `GET /status` · `GET /doctor` ·
`POST /plan` · `GET|POST /leases` · `POST /leases/{id}/renew` ·
`DELETE /leases/{id}` · `GET /workloads` · `POST /workloads/{id}/stop` ·
`GET /profiles` · `POST /profiles/{name}/activate` · `POST /mcp`.
Errors: `{"error": {"code", "message", "details"}}`.

## MCP tools

| Tool | Scope | Arguments |
| --- | --- | --- |
| `get_status` | read | none |
| `plan_workload` | read | `workload` |
| `acquire_lease` | mutate | `workload`, `owner`, `ttl_s?`, `idle_ttl_s?` |
| `release_lease` | mutate | `lease_id`, `owner` |
| `doctor` | read | none |

Agents: `plan_workload` before `acquire_lease`; always `release_lease` when done.

## CLI exit codes

0 ok · 1 check failed · 2 invalid input/config · 3 daemon unreachable ·
4 refused (4xx) · 5 auth (401/403) · 6 unavailable (5xx) · 7 lease lost (`run`) · 127 not executable (`run`).
