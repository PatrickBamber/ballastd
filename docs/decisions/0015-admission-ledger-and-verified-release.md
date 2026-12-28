# 0015: Memory-pool admission ledger, eviction, and verified release

Status: accepted, December 2026.

## Context

Local AI workloads (LLM servers, speech services, image generators) allocate gigabytes of
RAM or VRAM during startup and do not coordinate with each other. Starting two workloads at
once, crediting memory as free immediately when `SIGTERM` is sent, or double-counting a
loading model's memory all lead to OOM kills or severe swap thrashing. `ballastd` needs a
scheduling and admission model that works identically on unified memory (UMA) and discrete
GPU + RAM topologies, survives daemon crashes, and stays small enough to verify formally.

## Decision

### 1. Pure charge ledger mirrored in TLA+

Admission and startup decisions are computed by a pure, clock-free, I/O-free state machine
(`src/ballastd/ledger.py`) mirrored in `formal/BallastdLedger.tla` and checked by TLC.

For each physical memory pool `p`:

```text
headroom(p) = observed_available(p)
            + release_credit(p)
            - sum(debt(i, d) for domains d of workload i in pool p)
            - sum(hold(r)    for reservations r in pool p)
```

- A `RESERVED` workload owes its full declared charge.
- A launched workload (`STARTING`, `RUNNING`, or `STOPPING`) owes `max(0, charge - usage)`:
  memory it has already allocated is already missing from `observed_available(p)`, so it is
  not counted twice, while unmeasured or not-yet-allocated memory remains owed.
- `begin_start` clears any prior usage so the full charge is owed until a fresh sweep
  measures the process.
- Headroom is never clamped at zero; negative headroom is a visible overcommit.
- Swap is never credited as free memory (`usage_with_swap` is telemetry for people only).
- On Windows, when the commit guard is enabled (`[advanced] commit_guard = true`), every gate
  and plan also checks `commit_available - all_workload_debt - all_reservation_debt >= commit_floor_bytes + total_charge`
  across all pools, with no release credit. Without a reading of the limit, a non-zero charge is
  refused (`commit unobserved`) and nothing is evicted for it.

### 2. Synchronous critical sections on one event loop

In `src/ballastd/orchestrator/engine.py`, every ledger + SQLite mutation runs in a
synchronous critical section on the asyncio event-loop thread with no `await` inside. Each
critical section wraps one SQLite `BEGIN IMMEDIATE` transaction whose in-memory ledger update
runs last; if the ledger refuses, SQLite rolls back. If a commit fails after the ledger
changed, the engine marks itself inconsistent and fails closed until crash recovery runs.

Slow work — probe sweeps, driver launches/stops, readiness probes — runs outside critical
sections (in worker threads via `asyncio.to_thread` or between sections), so status reads
never block and independent pools make progress concurrently.

### 3. Per-pool startup gate and eviction switches

- **One startup per pool (`OneStartup`):** at most one workload may be `STARTING` in a given
  physical pool at a time. Workloads on separate discrete GPU pools start in parallel; two
  workloads sharing a UMA pool or the same GPU serialize their startup so neither races the
  other's allocation spike.
- **Eviction switch locks:** before stopping victims to make room, a request acquires the
  eviction switch on the affected pool(s), preventing a concurrent request from stealing the
  freed memory before admission completes.

### 4. Deterministic eviction planning and post-eviction cooldown

`src/ballastd/orchestrator/planner.py` is pure and computes an estimated victim set before
any process is stopped:

- Only `RUNNING`, `evictable = true` workloads that share a short pool and have
  `priority <= incoming_priority` are eligible. A workload never evicts one with a strictly
  higher priority. Reservations count as priority `0`.
- Candidates are ordered totally and deterministically by `(priority, last_active_ns, workload_id)`
  (lowest priority first, then longest idle, then ID).
- Greedy selection is followed by reverse pruning so no unnecessary victim is stopped.
- After an eviction (`src/ballastd/orchestrator/evictions.py`), the evicted profile enters a
  cooldown (default 60 s from verified stop, doubling on repeated evictions within an hour up
  to 15 min, in-memory only). While cooling, it may still start if it fits without evicting
  anything, preventing two agents from ping-ponging each other's models.

### 5. Three-way verified release before credit

Memory is never credited when a stop signal is sent. A victim's release is credited only
after three checks succeed: the driver reports stop completion, the containment scope
(cgroup / process group / Job Object) is drained, and a fresh probe sweep confirms the new
state. A workload can be credited at most once (`UniqueCredit`), and release credits expire
on the next sweep.

### 6. Attributed vs unattributed reservations

Work `ballastd` does not launch holds memory via `Reservation` (`src/ballastd/reservation.py`).
Without an attribution target, the reservation is held in full (`bytes`), making headroom a
conservative lower bound. If attributed once to a verified cgroup inode or `(pid, start_time)`
that does not overlap any workload scope or other target in the same pool, sweeps measure its
usage and only `max(0, bytes - usage)` stays owed.

## Alternatives considered

- **Optimistic admission (credit on `SIGTERM`, allow concurrent startups in one pool).**
  Faster to implement, but causes OOM kills when two models allocate simultaneously or a slow
  shutdown still holds VRAM when the next model starts. The broken TLA+ configs
  `earlyCredit`, `noGate`, `overbook`, and `skipCheck` in `formal/broken/` demonstrate these
  exact failures.
- **Global lock across the whole daemon.** Simpler concurrency, but stalls status reads and
  prevents independent discrete GPUs from starting workloads in parallel.
- **Centralized request proxy / router.** Putting `ballastd` in the HTTP inference path would
  enable queueing and graceful request draining before eviction, at the cost of coupling to
  every inference protocol and adding a latency hop. Kept out of scope (`SCOPE.md`); instead,
  evicted leases receive HTTP 410 `lease_evicted` with `reason`, `evicted_for`, and
  `retry_after_s`.
- **Priority-based preemption of `STARTING` workloads or pinned workloads.** Rejected to keep
  startup transitions monotonic and give operators a hard guarantee (`evictable = false`).

## Consequences

- **Safety invariants are machine-checked:** the core ledger and transition rules are
  exhaustively checked on bounded models by TLC (`formal/README.md`) and backed by property
  tests (`hypothesis`) and real-daemon E2E tests.
- **Conservative by design:** unattributed reservations and unmeasured memory stay owed in
  full, which can under-report available headroom rather than risk overbooking.
- **No request-level grace on eviction:** because `ballastd` stays out of the inference data
  path, an in-flight stream on an evicted server closes immediately; clients rely on lease
  status and `Retry-After` to handle eviction cleanly.
- **Cooldowns are in-memory:** restarting the daemon clears eviction history and cooldowns.
