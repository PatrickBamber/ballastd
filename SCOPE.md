# ballastd v0.1.0 scope

This document fixes what v0.1.0 is and is not, so the project stays small
enough to maintain and verify properly.

## In scope for v0.1.0

- **Single host only.** One `ballastd` daemon per machine, managing that
  machine's workloads.
- **Platforms:**
  - Linux unified-memory (UMA) systems, where CPU and accelerators share one
    memory pool.
  - Linux discrete NVIDIA GPUs (VRAM pool + system RAM pool).
  - Linux discrete AMD GPUs (VRAM/GTT pools + system RAM pool).
- **Memory pool model** that represents both unified and split pools from the
  start.
- **Charge ledger, leases, admission, eviction and per-domain startup gate.**
- **Crash recovery** from an atomic SQLite (WAL mode) state store, failing
  closed when state is unreadable or corrupt.
- **Workload drivers** that launch and stop processes via argv only (no shell).
- **Interfaces:** `ballast` CLI, local HTTP API, and an MCP server for agents.
- **Strict configuration and API validation**: unknown fields are rejected.
- **Declarative workload profiles** in configuration files.

## Non-goals for v0.1.0

- Multi-node or cluster orchestration, scheduling across machines, or remote
  placement.
- Reimplementing or wrapping inference engines (vLLM, llama.cpp, Ollama, etc.)
  beyond starting, stopping and observing them as processes.
- Model downloading, conversion, quantization or benchmarking.
- Container/Kubernetes orchestration.
- macOS / Apple Silicon support (planned for v0.2.0).
- Windows support.
- User accounts, multi-tenant authentication or network-exposed APIs beyond
  the local host/LAN use the operator explicitly configures.
- A graphical user interface.

## Maintainer principles

- Small, well-typed core; behaviour encoded in types, schemas and tests rather
  than prose.
- Every safety property is backed by tests, and core concurrency properties by
  a formal model where practical.
