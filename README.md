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

- `ballast` command-line interface
- Local HTTP API
- MCP server for AI agents

## Scope

See [SCOPE.md](SCOPE.md) for v0.1.0 boundaries and non-goals.

## Development

Requires Python 3.11+.

```sh
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

.venv/bin/pytest                 # unit + Hypothesis property tests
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
| `config.py`, `api/schemas.py` | Strict TOML config and HTTP API schemas |
| `store/` | Fail-closed SQLite (WAL) state store |
| `cli.py` | `ballast` command-line entry point |

## License

Apache-2.0. See [LICENSE](LICENSE).
