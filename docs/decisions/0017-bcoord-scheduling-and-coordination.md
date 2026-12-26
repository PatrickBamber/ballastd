# 0017: bcoord scheduling classes, cooperative benchmarks, and lock-based coordination

Status: accepted, December 2026.

## Context

[0011](0011-coord-add-on.md) established why `ballastd-coord` (`bcoord`) is a separate,
zero-dependency package in `packages/coord` and reported the trial measurements behind
preferring soft priorities over hard CPU limits and queues. This record documents the
scheduling, memory-coordination, and background-job architecture implemented inside `bcoord`
(`packages/coord/src/ballastd_coord/`).

## Decision

### 1. Three scheduling classes behind one platform interface

Every job runs in one of three classes (`rules.py`, `platforms/`):

| Class | Intent | OS priority mapping | Turn-taking |
| --- | --- | --- | --- |
| `latency` | Foreground / interactive work | High cgroup weight (`300` on Linux systemd), default QoS (macOS), normal priority (Windows/fallback) | Never waits for benchmarks or batch jobs |
| `batch` (default) | Builds, tests, indexing, heavy scripts | Low cgroup weight (`35`) + `nice 19` (Linux), `utility` QoS + `nice 19` (macOS; configurable to `background` or `nice`), below-normal priority (Windows), `nice 19` (fallback) | Waits while a benchmark waits or runs (except child jobs started by an already-running batch job when a benchmark is only waiting) |
| `benchmark` | Quiet measurements | High cgroup weight (`300`), default QoS / normal priority | One benchmark at a time (ordered by `(since, id)`); waits for active non-parked batch jobs to finish or pause |

Platform differences are isolated behind `platforms.Backend` (`linux-cgroup`, `macos-qos`,
`windows-priority`, `fallback-nice`). Hard CPU limits (`--cpus N`) are disabled by default
(`limits.allowed = false`) because they hurt throughput even on an idle machine.

### 2. Cooperative benchmark exclusivity with family-tree cycle avoidance

`bcoord` never sends `SIGSTOP` or freezes arbitrary processes from outside. Instead:

- New `batch` jobs wait while any benchmark is waiting or running, preventing starvation of
  waiting benchmarks.
- Running `batch` jobs can yield cooperatively by calling `bcoord checkpoint` between phases;
  `rules.must_pause` holds them only while a benchmark needs its turn.
- `rules.family` tracks parent-child job lineage so a job never waits for its own ancestor or
  descendant. `rules._parked` treats a batch job as parked if one of its descendants is
  paused at a checkpoint or waiting as a benchmark, preventing mutual deadlock when two
  scripts each launch nested benchmarks.
- If waiting exceeds `wait.longest_s` (default 900 s, overridable via `--max-wait`), `bcoord`
  exits with code `75` (`EX_TEMPFAIL` convention) without starting the command.

### 3. Dual-path memory admission (delegated to `ballastd` when present)

Memory checks are opt-in per job (`--mem SIZE`) and advisory (a promise, not a cgroup hard
limit):

- **With `ballastd` running and `ballast` on `PATH`:** `bcoord` wraps the command in
  `ballast reserve --no-evict`, delegating admission to `ballastd`'s ledger so batch jobs
  share the same memory accounting as managed models without ever evicting a model. On
  Windows, `runner.ram_pool` respects `ballastd`'s commit-limit bound when enforced.
- **Without `ballastd`:** `rules.memory_reason` compares `--mem` against host available
  memory minus `memory.headroom` (default `2 GiB`) minus outstanding promises from other
  running `bcoord` jobs (`max(0, promised - measured_used)`). Memory that cannot be read
  does not count as free: the job waits, and gives up with code `75`. On Windows, per-job usage is
  not measured so each job's full `--mem` counts until exit, and available memory is the
  minimum of free physical RAM and available commit space. On macOS, kernel memory pressure
  blocks any `--mem` job from starting.

### 4. Daemonless coordination via per-job file locks

`bcoord` runs no background daemon and opens no network port. Active jobs are tracked as
small JSON files in `~/.local/state/bcoord` (mode `0700` on POSIX) locked via `filelock.py`
(`flock` on POSIX, `msvcrt` on Windows). A job is considered alive if and only if its lock is
held; PIDs alone never decide liveness (avoiding PID-reuse and container PID-namespace false
positives). Files store class, program name or `--label`, memory, and PID — never arguments
or environment variables.

### 5. Per-job supervisor + watchdog for `bcoord submit` (Linux and macOS)

For jobs that must outlive an agent's shell turn (`bcoord submit`), `bcoord` still avoids a
central daemon (`supervisor.py`, `jobs.py`, `notify.py`):

- Each submitted job spawns a lightweight supervisor and a companion watchdog (both exit when
  the job ends). The supervisor runs `bcoord run`, preserving all priority, benchmark, and
  `ballastd` reservation rules unchanged.
- If the supervisor dies, the watchdog terminates the job cleanly, lets `ballast reserve`
  release its memory, marks the job `lost`, and still delivers completion notifications.
- Completion delivery is harness-agnostic: `--notify CMD` (argv-only, JSON on stdin +
  `BCOORD_*` env vars), `--webhook URL` (loopback-only unless `jobs.webhook_remote = true`
  with HTTPS, no redirects), or `--wake` (runs configurable `jobs.wake_command`, off by
  default).
- A failed `ps`, or an environment that cannot be read, never counts as "no process left":
  the job stays unfinished with the reason `ps_unavailable` or `environment_unreadable`, and
  a process that cannot be told apart from a stranger's is not signalled.
- Job records omit command arguments, environment, hooks, and webhook URLs, so crashed jobs
  are marked `lost` rather than silently re-executed.
- Idempotency is supported via `--key` (same command, options, and working directory return
  the existing job; mismatched options are refused).

## Alternatives considered

- **Central `bcoord` daemon.** Would simplify job queueing and reduce per-submitted-job
  overhead (~18 MiB for supervisor + watchdog on Linux arm64), at the cost of service
  installation, socket/port management, and lifecycle supervision. Rejected to keep `bcoord`
  zero-install and usable with `bcoord enable` alone.
- **External `SIGSTOP` / cgroup freezer for benchmarks.** Freezing arbitrary batch processes
  can hold database locks, time out network connections, or deadlock parent shells.
  Cooperative `bcoord checkpoint` avoids surprising running programs.
- **Strict FIFO queue for all batch jobs.** Trial measurements in [0011](0011-coord-add-on.md)
  showed queues reduced batch throughput from 106.6 to 18.4–48.3 jobs/min, whereas soft OS
  priority kept throughput at 109.8 jobs/min while cutting p95 foreground latency nearly in
  half.
- **Importing `ballastd` directly as a Python dependency.** Would couple `bcoord`'s release
  cycle and install footprint to FastAPI/Pydantic/Uvicorn. Invoking the `ballast` CLI keeps
  both packages decoupled and lets `ballast` handle token/endpoint discovery alone.

## Consequences

- **Zero dependencies and no background service** make `bcoord` trivial to adopt or disable
  (`bcoord disable`), and safe to run on machines without `ballastd`.
- **Cooperative scope:** only processes started via `bcoord` participate in benchmark turns
  and standalone memory promises; unmanaged processes are unaffected.
- **Platform asymmetry:** `bcoord submit` / `jobs` / `wait` / `output` / `cancel` are
  currently implemented for Linux and macOS only (refused cleanly on Windows), and `--cpus`
  is unavailable on Windows and `fallback-nice`.
- **Polling overhead:** waiting jobs poll lock files every 0.5 s (`_POLL_S`), which is
  negligible for a handful of jobs on one workstation but not designed for hundreds of
  concurrent queued jobs (`jobs.active` defaults to 32).
