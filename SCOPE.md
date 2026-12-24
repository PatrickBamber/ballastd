# ballastd v0.5.2 scope

This document fixes what v0.5.2 is and is not, so the project stays small
enough to maintain and verify properly.

## In scope for v0.5.2

- **One daemon per machine**, managing that machine's workloads and nothing else.
- **Linked machines** (`ballast link`, optional): one dashboard shows several daemons and
  recommends where to start a workload. The user confirms, and the daemon there admits it.
- **Platforms:**
  - Linux unified-memory (UMA) systems, where CPU and accelerators share one
    memory pool.
  - Linux discrete NVIDIA GPUs (VRAM pool + system RAM pool).
  - Linux discrete AMD GPUs (VRAM/GTT pools + system RAM pool).
  - macOS on Apple Silicon unified memory: native workloads
    in process groups, measured with `ps` and `vm_stat`. No containers, cgroups
    or PSI.
  - Windows with discrete AMD, NVIDIA or Intel GPUs (VRAM pool + system RAM pool):
    native processes in Job Objects, which end with the daemon.
  - Any of the three as a client of a remote daemon (plus `init`, `doctor` and
    `mcp config`).
- **Memory pool model** that represents both unified and split pools from the
  start.
- **Charge ledger, leases, admission, eviction and per-domain startup gate.**
- **Memory reservations** for work ballastd does not launch (`ballast reserve`),
  and a verified **drain** that releases everything (`ballast drain`).
- **Readiness probes** (loopback HTTP GET or TCP connect): a workload is
  `running` only once its probe passes.
- **Unified-memory usage** as cgroup working set plus NVML per-process GPU memory,
  for native and Docker workloads (NVIDIA).
- **AMD per-process usage** (Linux) from DRM fdinfo with an `amd-smi` fallback.
  Verified with unit tests and fixtures only; real AMD hardware is pending.
- **Attributed reservations**: a reservation that names a cgroup or process holds
  only what that job doesn't use yet; any other is held in full.
- **Headroom telemetry** that separates observed headroom, what reservations still
  hold and the bound used for admission, and shows how old the figures are.
- **Decision audit log**: one structured line per admission, eviction, lease,
  reservation and workload transition.
- **Crash recovery** from an atomic SQLite (WAL mode) state store, failing
  closed when state is unreadable or corrupt.
- **Workload drivers** that launch and stop processes via argv only (no shell),
  including single Docker containers (`driver = "docker"`).
- **Interfaces:** `ballast` CLI (including standing leases with
  `ballast lease`), local HTTP API, an MCP server for agents, and a small web GUI
  that the daemon serves at `/ui`. An optional tray icon (`ballast tray`) is one more
  client of that API.
- **Freeing idle memory** (`ballast optimise`): workloads that their own server proves to be
  idle are offered in a plan and stopped only after a confirmation.
- **Strict configuration and API validation**: unknown fields are rejected.
- **Declarative workload profiles** in configuration files.

## Non-goals for v0.5.2

- Cluster orchestration: placing, moving or restarting workloads on another machine without
  being asked, or routing model requests between machines.
- A hosted service or account.
- Reimplementing or wrapping inference engines (vLLM, llama.cpp, Ollama, etc.)
  beyond starting, stopping and observing them as processes.
- Model downloading, conversion, quantization or benchmarking.
- Kubernetes, Compose or other multi-container orchestration.
- Running containers as workloads on macOS.
- On Windows: Docker workloads, a service of the system (the daemon runs as a scheduled task
  of the user) and workloads that outlive the daemon.
- User accounts, multi-tenant authentication or network-exposed APIs beyond
  the local host/LAN use the operator explicitly configures.
- A graphical user interface beyond that built-in page (no desktop app, no
  frontend build or framework).

## Maintainer principles

- Small, well-typed core; behaviour encoded in types, schemas and tests rather
  than prose.
- Every safety property is backed by tests, and core concurrency properties by
  a formal model where practical.
