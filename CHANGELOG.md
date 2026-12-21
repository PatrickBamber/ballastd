# Changelog

All notable changes to `ballastd` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

Current state: `0.1.0.dev0` (pre-release, in development).

### Added

- **Install and onboarding (Phase 1)**
  - `ballastd` console script, an alias of `ballast`.
  - `cgroup_parent = "auto"` (`delegation.py`): it resolves to
    `<delegated unit cgroup>/workloads`, with the daemon in a `supervisor`
    leaf. `ballast doctor` checks the delegated subtree (and `--config` now
    also reads `BALLASTD_CONFIG`). `ballast init --detect` writes `auto` when
    systemd user delegation is available, and `serve` refuses an unresolvable
    `auto` with exit 2.
  - `ballast service install|uninstall|status|print` (`service.py`): a systemd
    user or system unit with `Delegate=yes`, `DelegateSubgroup=supervisor` and
    `KillMode=process`, or a macOS launchd LaunchAgent/Daemon rendered with
    `plistlib`. Writes are atomic, `--dry-run` changes nothing, foreign units
    aren't overwritten without `--force`, and `install` prints a linger hint
    when lingering is off.
  - `ballast mcp config --client claude-code|codex|cursor|generic` for stdio
    and streamable HTTP. The snippets reference `BALLASTD_TOKEN`, which the
    CLI client now reads as well as `BALLAST_TOKEN`.
  - `ballast init -o` creates missing parent directories (mode 0700).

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

### Fixed

- Interrogate review of the Phase 1 install flow:
  - `ballast service`: `--env-file` and log directories must be absolute
    paths, and `--env-file` is refused for launchd. A `$` in the executable
    path is no longer doubled (systemd never expands `argv[0]`). User units
    no longer get `After=network-online.target`. Plists carry a generator
    marker, so a hand-written plist with the same label counts as foreign.
    They also set `AbandonProcessGroup`, and `--no-enable` now sets
    `RunAtLoad` false.
  - `uninstall` stops nothing when no unit is installed and never deletes a
    foreign file or symlink. It keeps the unit and fails when deregistration
    fails; "not loaded" counts as already removed.
  - `install` checks platform and privileges before the config, and
    `status` reports service-manager errors.
  - `ballast mcp` builds its daemon client only when serving and has a
    `--token-env` option, which stdio snippets pass on. Snippet URLs are
    strictly validated, and rejected credentials are never echoed.
  - `cgroup_parent = "auto"`: self-migration needs an exact, readable
    `cgroup.procs` membership. The `workloads` child is prepared and verified.
    Delegation checks require a writable slice for non-root users, and a
    root doctor no longer reports OK without `/system.slice`.
  - `serve` validates `--no-tcp`, tokens and bind safety before touching
    cgroups.

- The formal-action table in the orchestrator engine docstring now matches the
  actions in `formal/BallastdLedger.tla`, and a test keeps the two in sync.
