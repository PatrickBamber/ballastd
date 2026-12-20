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

## License

Apache-2.0. See [LICENSE](LICENSE).
