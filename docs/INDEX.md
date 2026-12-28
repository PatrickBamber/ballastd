# Documentation Index (Diátaxis)

Documentation for **ballastd** and **bcoord** (`ballastd-coord`) is organised using the
[Diátaxis](https://diataxis.fr/) framework:

- **Tutorials** — hands-on, step-by-step lessons to get started.
- **How-to guides** — task-oriented recipes for specific operational or development goals.
- **Reference** — authoritative lookup tables for settings, CLI commands, APIs, and schemas.
- **Explanation** — architectural background and design rationale, plus Architecture Decision
  Records (ADRs).

---

## Tutorials (learning-oriented)

| Document | Covers |
| --- | --- |
| [Your first managed workload with ballastd](tutorials/first-managed-workload.md) | Run an isolated `--fake` daemon, plan workloads, acquire/release leases, and reserve memory. |
| [Coordinating heavy jobs with bcoord](tutorials/coordinating-jobs-with-bcoord.md) | Enable `bcoord`, run `batch`/`latency`/`benchmark` jobs, use `checkpoint`, and submit background jobs. |
| [Demo walkthrough](DEMO.md) | Explore the built-in dashboard and tray with three simulated linked machines (`ballast demo`). |

## How-to guides (task-oriented)

| Document | Covers |
| --- | --- |
| [Setting up ballastd](SETUP.md) | Install on Windows (AMD/NVIDIA), macOS, DGX Spark, or Linux; configure tokens, services, tray, and linked machines. |
| [How to tune Advanced settings](how-to/tune-advanced-settings.md) | View, change, and reset `[auto_optimise]`, `[ownership]`, `[advanced]`, and `bcoord` settings across UI, CLI, config, HTTP API, and MCP. |
| [How to guard heavy work](how-to/guard-heavy-work.md) | Run test suites and builds under the memory guard (`ballast-guard`), and choose what it may pause. |
| [Order waiting work](QUEUE.md) | Choose who goes first when several wait for memory: policies, settings, and the queue of all linked machines. |
| [How to integrate any agent or MCP client](how-to/integrate-any-agent-or-mcp-client.md) | Harness-agnostic guide for MCP (stdio/streamable-HTTP), CLI, caller identity claims, and `bcoord submit` hooks. |
| [Plugins for Claude Code, Codex and ChatGPT](PLUGINS.md) | Ready-made client marketplace plugins and skill setup. |
| [How to develop and verify ballastd and bcoord](how-to/develop-and-verify.md) | Run `pytest`, `ruff`, `mypy`, `packages/coord` tests, hygiene checks, and TLC formal checks. |
| [End-to-end verification runbook](verify-ballastd.md) | Full release and hardware verification procedures. |

## Reference (information-oriented)

| Document | Covers |
| --- | --- |
| [ballastd Reference](REFERENCE.md) | CLI, HTTP API, MCP tools, memory accounting, readiness, eviction rules, platforms, web GUI, idle workloads, and linked machines. |
| [Advanced settings Reference](reference/advanced-settings.md) | Exact names, types, defaults, ranges, precedence, state files, and surface matrix for `[auto_optimise]`, `[ownership]`, and `[advanced]`. |
| [Memory guard Reference](reference/guard.md) | `[guard]` settings, levels, `ballast-guard` commands, routes, state files, and limits of each system. |
| [bcoord Reference](reference/bcoord-reference.md) | Complete CLI, options, exit codes, submitted job states, `config.toml` keys, and platform matrix for `ballastd-coord`. |
| [bcoord Package README](../packages/coord/README.md) | Package overview, macOS QoS measurements, and quickstart for `packages/coord`. |
| [Scope](../SCOPE.md) and [Roadmap](ROADMAP.md) | Explicit in-scope features, non-goals, and planned milestones. |
| [Security](../SECURITY.md) | Security model, auth boundaries, and vulnerability reporting. |

## Explanation (understanding-oriented)

| Document | Covers |
| --- | --- |
| [Architecture and scheduling](explanation/architecture-and-scheduling.md) | How `ballastd`'s charge ledger, startup gate, eviction planner, verified release, and SQLite WAL store work, and how `bcoord` complements them. |
| [Formal TLA+ model](../formal/README.md) | Bounded M1 specification (`BallastdLedger.tla`), invariants checked by TLC, and 18 failure demonstrations. |

## Architecture Decision Records (`docs/decisions/`)

| ADR | Decision |
| --- | --- |
| [0001](decisions/0001-tray-stack.md) | Tray icon stack: Python with pystray and Pillow |
| [0002](decisions/0002-dashboard-metrics.md) | Dashboard live metrics (vLLM/Ollama and host) |
| [0003](decisions/0003-provider-switching.md) | Provider switching |
| [0004](decisions/0004-optimise.md) | Stopping idle workloads (Optimise and Auto Optimise) |
| [0005](decisions/0005-update-detection.md) | Update detection |
| [0006](decisions/0006-usage-patterns.md) | Usage patterns |
| [0007](decisions/0007-dashboard-access.md) | Dashboard access |
| [0008](decisions/0008-linked-environments.md) | Linked environments (mTLS, pairing, placement recommendations) |
| [0009](decisions/0009-supervision-and-sign-in.md) | Keeping the daemon running and signing in from the tray |
| [0010](decisions/0010-two-way-links.md) | Two-way links, introductions, and multiple routes |
| [0011](decisions/0011-coord-add-on.md) | Opt-in add-on (`ballastd-coord` / `bcoord`) for sharing the processor |
| [0012](decisions/0012-adaptive-auto-optimise.md) | Trial decision: no adaptive Auto Optimise mode; fixed tunable settings under Advanced |
| [0013](decisions/0013-owner-identity.md) | Reservation caller identity (`identity` claim vs `owner` vs `target`) |
| [0014](decisions/0014-daemon-tech-stack.md) | Core daemon tech stack (Python, FastAPI, Pydantic v2, SQLite WAL, zero-build UI, ctypes) |
| [0015](decisions/0015-admission-ledger-and-verified-release.md) | Memory-pool admission ledger, eviction, cooldowns, and 3-way verified release |
| [0016](decisions/0016-tunable-settings-books.md) | Sensible defaults up front, enthusiast settings under Advanced (`Book`) |
| [0017](decisions/0017-bcoord-scheduling-and-coordination.md) | `bcoord` scheduling classes, cooperative benchmarks, and lock-based coordination |
| [0018](decisions/0018-bench-and-tune.md) | A benchmark users can run (`ballast bench`), and careful tuning from it (`ballast tune`) |
| [0019](decisions/0019-queue-policies.md) | Queue policies: who goes first when several wait for memory |
| [0020](decisions/0020-harness-adapters.md) | No agent harness is assumed: adapters, polling as the fallback, and `bcoord mcp` |
| [0021](decisions/0021-macos-pressure-guard-and-crash-log.md) | The admission guard of macOS, its limits, and the crash log |
| [0022](decisions/0022-macos-kernel-figures-in-process.md) | Why the macOS guard reads the kernel in the daemon, fresh each time, and which call it must not use |
| [0023](decisions/0023-phone-pairing.md) | Pairing a phone with a QR code, and tokens without a terminal |
| [0024](decisions/0024-active-workload-guard.md) | A guard for heavy work that nobody declared |
