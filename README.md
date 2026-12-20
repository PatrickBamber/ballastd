# ballastd

**ballastd** is an agent-first local AI resource manager. The daemon (`ballastd`)
and its command-line client (`ballast`) coordinate which models, speech services
and other heavy workloads may use a machine's memory at the same time, so coding
agents, scripts and humans can start and switch workloads without triggering
out-of-memory kills or memory thrashing.

Status: **v0.1.0 in development**. Not yet released.

## What it does

- **Models memory pools explicitly.** Linux unified-memory systems (CPU and
  accelerators sharing one pool) and discrete NVIDIA/AMD GPUs with separate
  VRAM and system RAM pools.
- **Keeps a charge ledger.** Every admitted workload is charged its declared
  memory until its observed usage catches up, so recently started workloads are
  never forgotten by admission decisions.
- **Leases workloads to owners.** Workloads are leased to the agent or client
  that started them; leases are bound to processes/cgroups and released safely
  on exit, failure or daemon restart.
- **Gates startup per memory domain.** A workload only starts once eviction of
  other workloads has actually freed the memory it needs.
- **Guards against thrashing.** Memory pressure (PSI) and refault signals can
  block new admissions before the kernel OOM killer fires.

## Interfaces

- `ballast` command-line interface (`serve`, `status`, `plan`, `run`, `init --detect`,
  `doctor`, `calibrate`, `config check`, `state check`, `mcp`), with `--json` output
- Local HTTP API on `127.0.0.1:7433` (optional Unix socket); binding any other
  address requires scoped bearer tokens (`BALLASTD_READ_TOKEN`, `BALLASTD_MUTATE_TOKEN`)
- MCP server for AI agents: `ballast mcp --transport stdio`, or streamable HTTP at `/mcp`
  (tools: `get_status`, `plan_workload`, `acquire_lease`, `release_lease`, `doctor`)

```sh
ballast init --detect -o ballastd.toml     # read-only hardware detection
ballast doctor --config ballastd.toml
ballast serve --config ballastd.toml
ballast run my-model -- ./my-agent --task x   # lease held for the command's lifetime
```

The daemon holds an exclusive lock in `state_dir`. Keep its `launch-context` file
with the database. Recovery uses the recorded driver and cgroup parent to find
workloads interrupted during launch. Drain active leases before switching drivers
or changing the parent. If an older database contains an unbound starting workload,
startup stops for manual scope inspection.

The authenticated `GET /doctor` endpoint and MCP `doctor` tool inspect the daemon
host. The CLI `ballast doctor` checks the local host.

Agents: start with [AGENTS.md](AGENTS.md) or [llms.txt](llms.txt).
Verification: [docs/verify-ballastd.md](docs/verify-ballastd.md).

## Scope

See [SCOPE.md](SCOPE.md) for v0.1.0 boundaries and non-goals.

## Development

Requires Python 3.11+.

```sh
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

.venv/bin/pytest                 # unit, Hypothesis property and real-daemon E2E tests
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy                   # strict
```

Set `HYPOTHESIS_PROFILE=ci` for a longer property-test run.

Source layout (`src/ballastd/`):

| Module | Contents |
| --- | --- |
| `strict.py` | Strict Pydantic base model and integer-byte / identifier / duration types |
| `topology.py` | Memory pools (unified, VRAM, RAM) and the domain-to-pool mapping |
| `lifecycle.py` | Workload state machine |
| `ledger.py` | Charge ledger: headroom equation, safety floors, admission and startup gates, eviction switches, atomic probe sweeps (mirrors `formal/BallastdLedger.tla`) |
| `lease.py` | Owner-checked leases bound to process identity |
| `workload.py` | Workload profiles and argv-only launch specs |
| `drivers/`, `probes/` | Driver and probe protocols (cgroup-scoped release verification, per-workload usage), plus deterministic fakes |
| `config.py` | Strict TOML config |
| `store/` | Fail-closed SQLite (WAL) state store and migrations |
| `orchestrator/` | Admission/eviction engine, planner, PSI guard, reaper, crash recovery |
| `api/` | FastAPI server, scoped bearer auth, runtime wiring, strict schemas |
| `mcp/` | JSON-RPC 2.0 MCP server (stdio and streamable HTTP) |
| `cli.py`, `client.py` | `ballast` CLI and HTTP/Unix-socket client |
| `doctor.py`, `hostsetup.py` | Read-only doctor, `init` config generation, `calibrate` |

## License

Apache-2.0. See [LICENSE](LICENSE).
