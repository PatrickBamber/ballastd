# Changelog

All notable changes to `ballastd` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

Current state: `0.1.0.dev0` (pre-release, in development).

### Added

- **M1 — Core ledger, schemas, store, and formal model**
  - Bounded TLA+ specification (`formal/BallastdLedger.tla`) and 11 negative
    witness configs verifying headroom accounting, startup gating, verified
    release credit, timer invariants, and crash recovery.
  - Pure core domain modules (`topology`, `lifecycle`, `ledger`, `lease`,
    `workload`, `strict`, `config`) modeling unified (UMA) and split
    (VRAM + RAM) memory pools with strict Pydantic models forbidding unknown
    fields.
  - Fail-closed SQLite WAL state store (`store/`) with exact-schema validation
    and forward-only migrations.
- **M2 — Orchestrator, probes, drivers, API, CLI, and MCP**
  - Async orchestrator (`orchestrator/`) with deterministic eviction planner,
    PSI/refault thrash guard, TTL/idle/orphan lease reaper, and WAL crash
    recovery.
  - Linux host probes (`probes/`: UMA `/proc`, cgroup v2, NVML, ROCm sysfs,
    hardware detector) and argv-only drivers (`drivers/`: `process`, `demo`,
    `fake`, plus `docker` and `systemd` driver implementations).
  - Local FastAPI HTTP API (`api/`) on loopback + optional mode-0600 Unix
    socket with scoped bearer auth (`read` / `mutate`), fail-closed non-loopback
    bind refusal, and authenticated `GET /doctor`.
  - JSON-RPC 2.0 MCP server (`mcp/`) over stdio and streamable HTTP (`/mcp`)
    exposing `get_status`, `plan_workload`, `acquire_lease`, `release_lease`,
    and `doctor`.
  - `ballast` CLI (`serve`, `status`, `plan`, `run`, `init --detect`, `doctor`,
    `calibrate`, `config check`, `state check`, `mcp`) with stable exit codes
    and real-daemon E2E verification (`tests/test_e2e_daemon.py`,
    `docs/verify-ballastd.md`).
- **M2 hardening & release preparation**
  - Exclusive state-directory lock (`store/lock.py`), `launch-context` tracking,
    `ScopeOwner` reclaim for unbound `STARTING` launches, UDS ownership locking,
    and fail-closed inconsistency tracking.
  - GitHub Actions CI workflow (`.github/workflows/ci.yml`) covering Python
    3.11/3.12 lint, typecheck, tests, packaging build, OSS hygiene scan
    (`scripts/check_hygiene.py`), and TLC formal verification.
  - Community and security documentation (`CONTRIBUTING.md`, `SECURITY.md`,
    `CHANGELOG.md`).
