# Explanation: Architecture and scheduling in ballastd and bcoord

This document explains how `ballastd` and `bcoord` work together — and why each makes the
scheduling, accounting, and containment trade-offs it does.

For the concise decisions behind individual subsystems, see the
[Architecture Decision Records](../decisions/).

---

## Two complementary layers, zero coupling

Local AI machines experience two distinct kinds of contention:

1. **Memory contention (hard cliff):** loading two large models or running a heavy build
   alongside an LLM can exceed unified RAM or discrete VRAM, triggering OOM kills or severe
   swap thrashing.
2. **CPU and benchmark contention (latency jitter):** parallel builds, test suites, and
   indexing saturate CPU cores and slow interactive work or corrupt benchmark timings, even
   when memory is plentiful.

`ballastd` owns **memory**: it is a single-host daemon with a durable state store, a formal
charge ledger, process/container containment, and verified memory release.

`bcoord` (`packages/coord`) owns **CPU priority and cooperative batch/benchmark turns**: it
is a zero-dependency, daemonless CLI that wraps commands with OS priority controls and
file-lock coordination. Neither package imports the other. When both are present, `bcoord`
delegates `--mem` checks to `ballast reserve --no-evict` so batch jobs share `ballastd`'s
memory accounting without ever evicting loaded models.

---

## Inside `ballastd`: how memory admission stays safe

### Physical pools and domains

Hardware varies between unified memory (Apple Silicon, NVIDIA DGX Spark) and split memory
(discrete NVIDIA/AMD/Intel GPU VRAM + host RAM). `ballastd` separates **domains** (what a
workload profile declares in `charges`, such as `host` or `gpu0`) from **physical pools**
(the actual memory budgets measured by host probes).

- On unified memory, `host` and `gpu0` map to one shared `unified` pool.
- On a discrete GPU host, `host` maps to the `ram` pool and `gpu0` maps to `vram0`.

Usage is always attributed by physical pool. On a unified pool, cgroup host working set and
per-process NVML memory both count against the same pool. On a discrete GPU, VRAM never
counts against the RAM pool.

### The headroom equation

Every admission and startup gate evaluates `ChargeLedger` (`src/ballastd/ledger.py`), a pure
state machine mirrored in `formal/BallastdLedger.tla`:

```text
headroom(p) = observed_available(p)
            + release_credit(p)
            - sum(workload_debt in p)
            - sum(reservation_hold in p)
```

Two details prevent double-counting and overbooking:

- **Debt shrinks only with measured usage:** a `RESERVED` workload owes its full declared
  charge. Once launched (`STARTING`, `RUNNING`, or `STOPPING`), it owes
  `max(0, charge - observed_usage)`. Memory the process has already allocated is already
  missing from `observed_available(p)`, so subtracting only the *unallocated remainder*
  counts the workload's memory once. Whatever cannot be measured stays owed in full.
- **Swap is never free memory:** swap usage is shown to people in telemetry
  (`usage_with_swap`), but excluded from the ledger's usage so swapped pages never look like
  free headroom.

On Windows, VRAM allocations also consume the OS commit limit (RAM + page files). When
`[advanced] commit_guard` is enabled (the default), every gate and eviction plan adds a
host-wide commit-space check across all pools with no release credit. While that limit cannot
be read, new charges are refused (`commit unobserved`) and no eviction is planned.

### Synchronous critical sections and durable state

All mutations to the ledger and SQLite WAL store (`src/ballastd/store/sqlite.py`) run in
synchronous critical sections on the asyncio event loop with no `await` inside. Each
mutation executes in a SQLite `BEGIN IMMEDIATE` transaction with the in-memory ledger step
last; if the ledger refuses, SQLite rolls back. Slow operations — OS probe sweeps, launching
or stopping processes/containers, HTTP/TCP readiness probes — run outside critical sections
in worker threads.

Because the store is fail-closed, opening the database validates its header,
`application_id`, exact DDL schema, `quick_check`, `foreign_key_check`, and cross-table
lifecycle invariants before serving traffic.

### Startup gating, eviction, and verified release

1. **Per-pool startup gate (`OneStartup`):** only one workload may be `STARTING` in a given
   physical pool at a time. Workloads on independent discrete GPUs start in parallel; two
   workloads sharing a UMA pool serialize their startup spikes.
2. **Deterministic eviction planning (`orchestrator/planner.py`):** when a pool lacks room,
   the planner considers only `RUNNING`, `evictable = true` workloads sharing a short pool
   with `priority <= incoming_priority`. Candidates are ordered by `(priority, last_active_ns,
   workload_id)` — lowest priority first, then longest idle. After greedy selection,
   redundant victims are pruned in reverse order.
3. **Eviction switch lock:** before stopping victims, the incoming request locks the
   affected pool's eviction switch so no concurrent request can claim the freed memory.
4. **Three-way verified release:** memory is never credited on `SIGTERM`. A victim's memory
   is credited only once the driver confirms exit, its containment scope (cgroup v2 on
   Linux, process group on macOS, Job Object on Windows) is drained, and a fresh probe sweep
   confirms the pool's state.
5. **Post-eviction cooldown (`orchestrator/evictions.py`):** an evicted profile cannot evict
   other workloads again during its cooldown (60 s default, doubling on repeated evictions
   within an hour up to 15 min), preventing two agents from ping-ponging each other's models.
   It can still start immediately if it fits without evicting anything.

### Idle reclamation vs admission eviction

Admission eviction happens synchronously when incoming work needs room and respects
`priority`. Idle reclamation (`ballast optimise` and Auto Optimise) is separate:

- A workload is `Idle` only when its own server's metrics prove zero running/waiting
  requests and unchanged token counters for `idle_after_s`, with no lease renewals and no
  measurement gaps. Anything without metrics (or with a failed/timed-out probe) is `Unknown`
  and never reclaimed.
- Recently active workloads (3+ uses in the last hour by default) and `reclaim_idle = false`
  workloads are held back.
- Auto Optimise starts `off` after every daemon restart and acts only after unbroken low
  headroom for the configured duration, re-checking the server right before stopping.
  Thresholds are fixed user-tunable settings under Advanced (see
  [ADR 0012](../decisions/0012-adaptive-auto-optimise.md) and
  [ADR 0016](../decisions/0016-tunable-settings-books.md)).

---

## Inside `bcoord`: cooperative scheduling without a daemon

`bcoord` deliberately avoids a central service, network ports, and external process
freezing:

- **Soft priorities first:** `batch` jobs run at low OS weight (`CPUWeight = 35` + `nice 19`
  on Linux systemd, `utility` QoS + `nice 19` on macOS, below-normal priority on Windows),
  so they use 100% of an idle CPU and immediately yield when `latency` or interactive work
  needs cores.
- **Cooperative benchmarks:** at most one `benchmark` runs at a time. New `batch` jobs wait
  while a benchmark waits or runs; running `batch` jobs pause only if they call
  `bcoord checkpoint`. Family-tree tracking (`rules.family`, `_parked`) prevents deadlocks
  when a batch script launches nested jobs or benchmarks.
- **Lock-based liveness:** every running job holds an OS file lock on its state file in
  `~/.local/state/bcoord`. If a process dies, the kernel releases the lock immediately, so
  `bcoord` never relies on PID reuse heuristics.
- **Background jobs (`bcoord submit`):** on Linux and macOS, each submitted job gets a
  lightweight supervisor and watchdog that exit with the job, preserving the exact same
  `bcoord run` rules and `ballast reserve` cleanup without introducing a persistent daemon.
